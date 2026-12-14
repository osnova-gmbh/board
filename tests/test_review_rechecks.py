"""The review gate after a review (board/reviewgate.py): passes kept per kind, a re-check of must-fix items against the
fix's diff, a full re-review only for a large fix or one outside the reviewed work, no re-review for a small test or
documentation fix or for follow-ups to findings, one security review per thread, and the thread's own work measured:
the pull request of its latest answer, its own changes in a folder it shares, one review for two threads on one worktree.
Run:  python -I tests\\test_review_rechecks.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-rechecks-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, reviewgate, reviews, store
assert config.DATA == TMP, "tests must never touch the real data folder"

DONE = "Fixed it; all 12 tests pass.\nDONE: fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout


def new_repo(name):
    repo = TMP / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "base.py")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def lines(n, word="v"):
    return "".join(f"{word}{i} = {i}\n" for i in range(n))


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        self.n = 0

    def thread(self, tid="T1", **kw):
        t = {"id": tid, "title": "demo", "cwd": str(TMP), "status": "working", "run": "idle", **kw}
        store.state["threads"][tid] = t
        return t

    def answered(self, answer=DONE, tid="T1"):
        self.n += 1
        m = {"id": f"m{self.n}", "thread": tid, "text": "go", "at": stamp(), "state": "answered", "answer": answer,
             "answeredAt": stamp()}
        store.state["messages"].append(m)
        return m


class InAWorktree(Base):
    """A thread working in its own worktree: the snapshot keeps the commit, and the fix is measured against it."""

    def setUp(self):
        super().setUp()
        self.repo = new_repo(f"repo{time.time_ns()}")
        self.wt = self.repo / ".worktrees" / "feature"
        git(self.repo, "worktree", "add", "-q", "-b", "feat/x", str(self.wt))
        (self.wt / "app.py").write_text(lines(200), encoding="utf-8")
        (self.wt / "grants.py").write_text("def grant(step):\n    return step\n", encoding="utf-8")
        git(self.wt, "add", ".")
        git(self.wt, "commit", "-q", "-m", "feature")
        self.t = self.thread(cwd=str(self.repo))
        store.state["messages"].append({"id": "m0", "thread": "T1", "text": "Build it in .worktrees/feature.", "at": stamp(),
                                        "state": "answered", "answer": "Started in .worktrees/feature.\nDONE: x"})
        self.answered()

    def review(self, kind, verdict, must="nothing"):
        """A gated review of this kind starts now and comes back with this verdict."""
        g = reviewgate.gate("T1", self.t)
        self.assertEqual(g.get("review"), kind, g)
        seen = reviewgate.snapshot("T1", self.t)
        reviewgate.started(self.t, kind)
        reviewgate.record("T1", self.t, kind, verdict, must, seen)
        return g

    def commit(self, name, text, msg="fix"):
        (self.wt / name).write_text(text, encoding="utf-8")
        git(self.wt, "add", ".")
        git(self.wt, "commit", "-q", "-m", msg)
        self.answered()

    def test_the_whole_worktree_is_measured_against_its_merge_base(self):
        a = reviewgate.assess("T1", self.t)
        self.assertTrue(a["where"].endswith(".worktrees/feature"))
        self.assertEqual((a["code_files"], a["code_lines"]), (2, 202))
        self.assertEqual(a["risks"], ["authority"])
        self.assertEqual(a["reviews"], [("quality", "deep"), ("security", "deep")])

    def test_a_fix_is_rechecked_with_the_must_fix_items_and_the_fix_diff(self):
        self.review("quality", "concerns", "app.py: v3 must be 4")
        self.commit("app.py", lines(200).replace("v3 = 3", "v3 = 4"))
        g = reviewgate.gate("T1", self.t)
        self.assertEqual((g["review"], g["mode"]), ("quality", "recheck"))
        rc = g["recheck"]
        self.assertEqual(rc["must"], "app.py: v3 must be 4")
        self.assertIn("+v3 = 4", rc["diff"])
        self.assertNotIn("v100", rc["diff"], "only the fix, not the whole work")
        self.assertEqual((rc["lines"], rc["files"]), (2, ["app.py"]))
        # the reviewer is told to check only those items, with that diff
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "reviewKind": "quality",
                                        "reviewSeen": {"where": str(self.wt)}, "reviewRecheck": rc}
        text = reviews.what_to_review(store.state["threads"]["T9"], "quality")
        self.assertIn("RE-CHECK after a fix", text)
        self.assertIn("> app.py: v3 must be 4", text)
        self.assertIn("+v3 = 4", text)

    def test_a_large_fix_gets_a_full_review(self):
        self.review("quality", "concerns", "app.py: wrong")
        self.commit("app.py", lines(200) + lines(160, "w"))
        g = reviewgate.gate("T1", self.t)
        self.assertEqual(g["mode"], "full")
        self.assertIn("the fix is 160 lines", g["why"])

    def test_a_fix_outside_the_reviewed_work_gets_a_full_review(self):
        self.review("quality", "concerns", "app.py: wrong")
        self.commit("other.py", "y = 2\n")
        g = reviewgate.gate("T1", self.t)
        self.assertEqual(g["mode"], "full")
        self.assertIn("outside the finding (other.py)", g["why"])

    def test_a_file_the_finding_names_is_inside_it(self):
        self.review("quality", "concerns", "board/other.py must check the size too")
        self.commit("other.py", "y = 2\n")
        self.assertEqual(reviewgate.gate("T1", self.t)["mode"], "recheck")

    def test_a_small_test_or_docs_fix_gets_no_re_review(self):
        self.review("quality", "concerns", "add a test for v3")
        (self.wt / "tests").mkdir()
        self.commit("tests/test_app.py", "def test_v3():\n    assert True\n")
        self.assertIsNone(reviewgate.due(self.t, "quality", reviewgate.assess("T1", self.t)))
        self.commit("README.md", lines(30, "doc"))                     # past 20 lines: re-checked
        self.assertEqual(reviewgate.gate("T1", self.t)["review"], "quality")

    def test_a_security_fix_keeps_the_quality_pass(self):
        """12 Dec: every new run cleared the other kind's pass, so a security fix ran quality again."""
        self.review("quality", "ok")
        self.review("security", "concerns", "grants.py: grant() lets every step through")
        self.commit("grants.py", "def grant(step):\n    return step if step.allowed else None\n")
        g = reviewgate.gate("T1", self.t)
        self.assertEqual((g["review"], g["mode"]), ("security", "recheck"))
        reviewgate.started(self.t, "security")
        reviewgate.record("T1", self.t, "security", "ok", "nothing", reviewgate.snapshot("T1", self.t))
        self.assertEqual(set(reviewgate.gate("T1", self.t)), {"assessment"})

    def test_security_runs_once_per_thread(self):
        self.review("quality", "ok")
        self.review("security", "ok")
        self.commit("grants.py", "def grant(step):\n    return None\n" + lines(10))
        self.assertEqual(set(reviewgate.gate("T1", self.t)), {"assessment"})

    def test_follow_ups_to_findings_get_no_new_review(self):
        """12 Dec: ok plus should-fix items, a new pull request, a full review again, three times over."""
        self.review("quality", "ok")
        reviewgate.findings_sent(self.t)                     # its should-fix items went to the thread
        self.commit("app.py", lines(200) + lines(300, "w"))  # a big follow-up
        self.assertIsNone(reviewgate.due(self.t, "quality", reviewgate.assess("T1", self.t)))

    def test_much_new_work_after_a_pass_without_findings_is_reviewed_again(self):
        self.review("quality", "ok")
        self.commit("app.py", lines(200) + lines(300, "w"))
        g = reviewgate.gate("T1", self.t)
        self.assertEqual((g["review"], g["mode"]), ("quality", "full"))

    def test_the_count_stops_at_three_starts_of_any_kind(self):
        self.review("quality", "concerns", "app.py: wrong")
        self.commit("app.py", lines(200).replace("v1 = 1", "v1 = 2"))
        self.review("quality", "ok")
        self.review("security", "concerns", "grants.py: wrong")
        self.commit("grants.py", "def grant(step):\n    return None\n")
        g = reviewgate.gate("T1", self.t)
        self.assertIn("stop", g)
        self.assertEqual(reviewgate.at_limit(self.t)[:1], ["security"] if self.t.get("reviewLimit") else ["quality"])

    def test_two_threads_on_one_worktree_are_not_both_reviewed(self):
        other = self.thread("T2", cwd=str(self.repo))
        store.state["messages"].append({"id": "x1", "thread": "T2", "text": "Help in .worktrees/feature.", "at": stamp(),
                                        "state": "answered", "answer": "Worked in .worktrees/feature. Tests pass.\nDONE: x"})
        self.review("quality", "ok")
        self.review("security", "ok")
        g = reviewgate.gate("T2", other)
        self.assertEqual(set(g), {"assessment"}, g)
        self.assertIn("is T1's", g["assessment"]["why"])


class ReviewOfTheGate(Base):
    """An independent review of the gate (13 Dec): its own files were no risk, secrets outside code went unseen, a new
    risk after the security pass and a security "concerns" verdict were never looked at again."""

    def test_a_change_to_the_gate_or_the_permission_checks_is_authority(self):
        for p in ("board/reviewgate.py", "board/reviews.py", "board/decisions.py", "perm_mcp.py", "pi_gate.py", "pi_gate.ts",
                  "board/policy.py", "board/useronly.py"):
            with self.subTest(p=p):
                self.assertIn("authority", [r for r, _ in reviewgate.risks({"paths": [p], "added_by": {p: "x = 1"}})])
        self.assertEqual(reviewgate.risks({"paths": ["lib/thresholds.py"], "added_by": {"lib/thresholds.py": "x = 1"}}), [])

    def test_literal_secrets_and_bank_numbers_count_in_any_file(self):
        cases = [("config.json", "token: ghp_" + "a" * 36, "secrets"), ("tests/fixtures/app.json", "key: sk-" + "b" * 24, "secrets"),
                 ("notes.txt", "-----BEGIN RSA PRIVATE KEY-----", "secrets"), ("run.log", "AKIA" + "C" * 16, "secrets"),
                 ("docs/setup.md", "xoxb-" + "1" * 20, "secrets"), ("export.csv", "DE89 3704 0044 0532 0130 00", "confidential-data")]
        for path, text, risk in cases:
            with self.subTest(path=path):
                found = dict(reviewgate.risks({"paths": [path], "added_by": {path: text}}))
                self.assertIn(risk, found)
                if risk == "secrets":
                    self.assertTrue(found[risk].endswith("…") and len(found[risk]) <= 9, "never copied into the log")
                a = reviewgate.judge({"files": 1, "lines": 1, "paths": [path], "per_file": {path: 1}, "added_by": {path: text}},
                                     "Done; tests pass.")
                self.assertIn(("security", "deep"), a["reviews"])
        rows = {"data/export.json": '{"name": "A. Buyer", "mail": "a.buyer@shop-mail.de"}'}
        self.assertIn("confidential-data", dict(reviewgate.risks({"paths": list(rows), "added_by": rows})))
        for path, text in (("data/demo.json", '{"mail": "user@example.com"}'), ("docs/contact.md", "write to team@shop-mail.de"),
                           ("app.py", 'SENDER = "bot@shop-mail.de"')):
            with self.subTest(path=path):
                self.assertNotIn("confidential-data", dict(reviewgate.risks({"paths": [path], "added_by": {path: text}})))
        prose = {"README.md": "never put a token, a password or a session cookie in a file"}
        self.assertEqual(reviewgate.risks({"paths": list(prose), "added_by": prose}), [])

    def test_sign_in_code_is_a_risk_but_the_words_in_prose_are_not(self):
        for line in ("if user.is_authenticated:", "resp.set_cookie('s', v)", "csrf_token = make()", "def login(user, pw):",
                     "claims = jwt.decode(t, key)"):
            with self.subTest(line=line):
                self.assertIn("secrets", [r for r, _ in reviewgate.risks({"paths": ["web/app.py"], "added_by": {"web/app.py": line}})])
        for line in ("# log in first", "msg = 'your session ended, log in again'", "# delete the token"):
            with self.subTest(line=line):
                self.assertEqual(reviewgate.risks({"paths": ["web/app.py"], "added_by": {"web/app.py": line}}), [])

    def test_a_new_risk_after_the_security_pass_is_reviewed(self):
        t = self.thread()
        ok = {"work": "m1", "sig": "s1", "risks": ["authority"], "at": stamp()}
        t["reviewOk"] = {"quality": dict(ok), "security": dict(ok)}
        a = {"risks": ["authority"], "reviews": [], "code_lines": 10, "measure": {"files": 1, "sig": "s2"}, "why": ""}
        self.assertIsNone(reviewgate.due(t, "security", a, delta=lambda s, c: None))
        a["risks"] = ["authority", "network"]
        d = reviewgate.due(t, "security", a, delta=lambda s, c: None)
        self.assertEqual(d["mode"], "full")
        self.assertIn("network", d["why"])

    def test_the_security_review_waits_for_green_checks(self):
        """The task: security at the end, after quality passed and CI is green. Red checks go back to the thread."""
        t = self.thread(cwd=str(TMP / "nowhere"))
        t["reviewOk"] = {"quality": {"work": "m1", "sig": "s1", "at": stamp()}}
        self.answered("Done, but 2 tests failed in CI.\nDONE: x")
        old = reviewgate.work_of
        reviewgate.work_of = lambda tid, th: {"files": 1, "lines": 20, "paths": ["board/grants.py"], "per_file": {"board/grants.py": 20},
                                              "added_by": {"board/grants.py": "x = 1"}, "sig": "s1"}
        try:
            g = reviewgate.gate("T1", t)
            self.assertEqual(g.get("kind"), "security")
            self.assertIn("checks are not green", g["hold"])
            self.assertNotIn("review", g)
            self.answered("Fixed the two tests; all tests pass.\nDONE: x")
            self.assertEqual(reviewgate.gate("T1", t).get("review"), "security")
        finally:
            reviewgate.work_of = old

    def test_a_security_review_passes_only_with_ok(self):
        t = self.thread()
        seen = {"work": "m1", "sig": "s1"}
        self.assertFalse(reviewgate.record("T1", t, "security", "concerns", "nothing", seen, "the token is logged in debug mode"))
        self.assertEqual(t["reviewFix"]["security"]["must"], "the token is logged in debug mode")
        self.assertTrue(reviewgate.record("T1", t, "quality", "concerns", "nothing", seen, "rename x"))
        seen = {**seen, "finding_ids": {"security": [item["id"] for item in t["reviewFix"]["security"]["items"]]}}
        self.assertTrue(reviewgate.record("T1", t, "security", "ok", "nothing", seen))
        self.assertNotIn("security", t.get("reviewFix") or {})

    def test_accepting_at_the_limit_logs_the_risks_left_unreviewed(self):
        t = self.thread(gateStarts=3)
        reviewgate.mark_limit(t, "security", ["authority", "secrets"])
        reviewgate.accept("T1", t, "orchestrator", "fine as it is")
        self.assertEqual(t["gateAccepted"]["security"]["unreviewed"], ["authority", "secrets"])
        d = [x for x in store.recent_decisions("T1", n=9) if x["decision"] == "review-limit"][-1]
        self.assertEqual(d["security_skipped"], ["authority", "secrets"])

    def test_code_named_but_not_measurable_fails_closed(self):
        a = reviewgate.judge({}, "Changed web/app.py; tests pass.\nDONE: x")
        self.assertEqual(a["reviews"], [("quality", "deep")])
        self.assertEqual(reviewgate.judge({}, "Changed web/app.py; tests pass.", "small")["reviews"], [])
        self.assertEqual(reviewgate.judge({}, "Wrote the summary; checked every figure.")["reviews"], [])


class OwnWork(Base):
    def test_the_pull_request_of_the_latest_answer(self):
        cases = [
            (["Opened PR #192.", "Opened PR #195 for the should-fix items (the first was #192)."], "195"),
            (["Merged PR #186.", "DONE: merged #199; #186 stays merged\nLEFT: nothing"], "199"),
            (["**DONE:** PR #12 is green\nLEFT: nothing"], "12"),
            (["Started.", "No pull request yet."], ""),
            (["Opened pull request #7.", "Rebased; checks pass."], "7"),
        ]
        for answers, want in cases:
            with self.subTest(answers=answers):
                self.assertEqual(reviewgate.latest_pr(answers), want)

    def test_a_branch_name_no_longer_picks_the_pull_request(self):
        t = self.thread(cwd=str(new_repo(f"prs{time.time_ns()}")))
        store.state["messages"].append({"id": "m0", "thread": "T1", "text": "Work on branch fix/mine.", "at": stamp(),
                                        "state": "answered", "answer": "Opened PR #7 on fix/mine.\nDONE: x"})
        self.answered("Opened PR #8 with the should-fix items.\nDONE: PR #8 is green")
        asked = []
        old = reviewgate.pr_diff
        reviewgate.pr_diff = lambda cwd, n: asked.append(n) or {"files": 1, "lines": 3, "paths": ["x.py"], "pr": n,
                                                                 "where": f"PR #{n}", "sig": f"pr:{n}", "branch": "fix/mine" if n == "7" else "fix/other"}
        try:
            self.assertEqual(reviewgate.work_of("T1", t)["where"], "PR #8")
        finally:
            reviewgate.pr_diff = old
        self.assertEqual(asked, ["8"])

    def test_a_thread_in_a_shared_folder_is_measured_on_its_own_changes(self):
        """12 Dec: a judge thread in the repository's main folder was measured as the folder's 148-file change."""
        repo = new_repo(f"shared{time.time_ns()}")
        git(repo, "checkout", "-q", "-b", "experiment")
        (repo / "old.py").write_text(lines(500), encoding="utf-8")       # other work, before the thread started
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "earlier experiment")
        (repo / "stale.py").write_text(lines(50), encoding="utf-8")
        old = time.time() - 3600
        os.utime(repo / "stale.py", (old, old))
        time.sleep(1.1)
        t = self.thread(cwd=str(repo), created=stamp())
        time.sleep(1.1)
        (repo / "report.md").write_text("# verdict\n" + "ok\n" * 40, encoding="utf-8")
        (repo / "judge.py").write_text(lines(10), encoding="utf-8")
        self.answered("Wrote report.md with judge.py; checks pass.\nDONE: x")
        w = reviewgate.work_of("T1", t)
        self.assertEqual(sorted(w["paths"]), ["judge.py", "report.md"])
        a = reviewgate.assess("T1", t, w)
        self.assertEqual((a["code_files"], a["code_lines"], a["reviews"]), (1, 10, []))

    def test_a_main_folder_is_no_worktree_however_git_spells_its_path(self):
        """13 Dec: on the Windows runner the temp folder is C:\\Users\\RUNNER~1\\...; git named the repository's .git
        once by its short name and once by its long one, and the main folder counted as a worktree of its own."""
        repo = new_repo(f"spelled{time.time_ns()}")
        long_dir = str(repo / ".git")
        spellings = [long_dir.replace("\\", "/"), long_dir + os.sep]
        if sys.platform == "win32":                 # case and short names are the same folder only on Windows
            spellings.append(long_dir.upper())
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(long_dir, buf, 1024):
                spellings.append(buf.value)
        old = reviewgate._git
        try:
            for other in spellings:
                with self.subTest(other=other):
                    reviewgate._git = lambda cwd, *a, other=other, **k: (f"{long_dir}\n{other}\n" if "--git-common-dir" in a
                                                                         else old(cwd, *a, **k))
                    self.assertFalse(reviewgate.linked_worktree(str(repo)))
        finally:
            reviewgate._git = old
        wt = TMP / f"wt{time.time_ns()}"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "side")
        self.assertTrue(reviewgate.linked_worktree(str(wt)))


if __name__ == "__main__":
    unittest.main()
