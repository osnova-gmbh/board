"""Review completion, incremental findings, risk deletions and every counted start."""
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-findings-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, decisions, reviewgate, reviews, store, threads
assert config.DATA == TMP

SPEC = importlib.util.spec_from_file_location("gate_history", HERE / "tests/review_gate_on_history.py")
history = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(history)


class Findings(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update(threads={}, messages=[], permissions=[])
        store.procs.clear()
        self.t = {"id": "T1", "title": "demo", "cwd": str(TMP), "status": "working", "run": "idle"}
        store.state["threads"]["T1"] = self.t
        self.d = {"files": 1, "lines": 200, "paths": ["app.py"], "per_file": {"app.py": 200},
                  "sig": "current", "where": "/work/.worktrees/demo", "added_by": {"app.py": "x = 1"}}
        self.a = {**reviewgate.judge(self.d, "Tests pass"), "work": "m1"}
        self.seen = {"work": "m1", "sig": "current", "where": self.d["where"], "paths": ["app.py"]}
        for obj, name in ((store, "save_and_push"), (store, "log_decision")):
            patcher = mock.patch.object(obj, name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def review_thread(self, **kw):
        rt = {"id": "T9", "kind": "review", "reviewOf": "T2", "reviewKind": "quality",
              "reviewSeen": dict(self.seen), **kw}
        store.state["threads"]["T9"] = rt
        return rt

    def gate(self):
        with mock.patch.object(reviewgate, "assess", return_value=dict(self.a)):
            return reviewgate.gate("T1", self.t)

    def test_pending_requires_matching_signature_and_verdict(self):
        rt = self.review_thread()
        rt["reviewSeen"]["sig"] = "old"
        self.assertEqual(self.gate()["review"], "quality")
        rt["reviewSeen"]["sig"] = "current"
        self.assertEqual(self.gate()["pending"], "T9")
        self.assertEqual(reviewgate.covered("T1", "quality", self.a), "")
        rt["reviewDone"] = True
        self.assertEqual(self.gate()["review"], "quality")
        store.state["threads"]["T2"] = {"reviewOk": {"quality": dict(self.seen)}}
        self.assertNotIn("review", self.gate())

    def test_later_security_concerns_revoke_pass_and_require_recheck(self):
        self.review_thread(reviewOf="T1", reviewKind="security")
        with mock.patch.object(reviews, "send_findings"):
            for n, summary in enumerate(({"verdict": "ok", "must_fix": "nothing"},
                                         {"verdict": "concerns", "must_fix": "nothing", "should_fix": "token leaks"})):
                reviews.deliver_review("T1", "T9", "security", summary, str(summary), False, run=str(n))
        self.assertNotIn("security", self.t["reviewOk"])
        self.assertIn("token leaks", self.t["reviewFix"]["security"]["must"])
        self.assertIsNotNone(reviewgate.due(self.t, "security", self.a))

    def test_another_threads_pass_cannot_clear_our_outstanding_findings(self):
        reviewgate.record("T1", self.t, "quality", "concerns", "fix guard", self.seen)
        store.state["threads"]["T2"] = {"reviewOk": {"quality": dict(self.seen)}}
        self.assertEqual(self.gate()["review"], "quality")

    def test_legacy_findings_can_be_verified_by_a_new_snapshot(self):
        self.t["reviewFix"] = {"quality": {"must": "guard missing", "seen": self.seen, "paths": ["app.py"]}}
        with mock.patch.object(reviewgate, "work_of", return_value=self.d):
            seen = reviewgate.snapshot("T1", self.t)
        self.assertTrue(reviewgate.record("T1", self.t, "quality", "ok", "nothing", seen))

    def test_incremental_findings_survive_a_recheck_started_before_they_arrived(self):
        reviewgate.record("T1", self.t, "quality", "concerns", "A: guard missing", self.seen, review="T9")
        with mock.patch.object(reviewgate, "work_of", return_value=self.d):
            before_b = reviewgate.snapshot("T1", self.t)
        later = {**self.seen, "sig": "later", "work": "m2"}
        reviewgate.record("T1", self.t, "quality", "concerns", "B: validation missing", later, review="T10")
        fix = self.t["reviewFix"]["quality"]
        self.assertIn("A: guard missing", fix["must"])
        self.assertIn("B: validation missing", fix["must"])
        self.assertEqual([(x["review"], x["seen"]["sig"]) for x in fix["items"]], [("T9", "current"), ("T10", "later")])
        self.assertFalse(reviewgate.record("T1", self.t, "quality", "ok", "nothing", self.seen))
        self.assertEqual(len(self.t["reviewFix"]["quality"]["items"]), 2)
        self.assertFalse(reviewgate.record("T1", self.t, "quality", "ok", "nothing", before_b))
        self.assertEqual(self.t["reviewFix"]["quality"]["must"], "B: validation missing")
        with mock.patch.object(reviewgate, "work_of", return_value=self.d):
            after_b = reviewgate.snapshot("T1", self.t)
        self.assertTrue(reviewgate.record("T1", self.t, "quality", "ok", "nothing", after_b))
        self.assertNotIn("quality", self.t["reviewFix"])

    def test_accept_logs_new_risks_despite_an_older_security_pass(self):
        self.t.update(gateStarts=3, reviewOk={"security": {"risks": ["authority"]}})
        reviewgate.mark_limit(self.t, "security", ["authority", "network"])
        reviewgate.accept("T1", self.t, "orchestrator", "accept")
        self.assertEqual(self.t["gateAccepted"]["security"]["unreviewed"], ["network"])
        self.assertEqual(store.log_decision.call_args.args[0]["security_skipped"], ["network"])

    def test_every_non_user_start_stops_at_cap_but_user_start_is_allowed(self):
        self.t["gateStarts"] = 3
        with (mock.patch.object(reviewgate, "snapshot", return_value=self.seen),
              mock.patch.object(threads, "new_thread", return_value="T10") as new,
              mock.patch.object(decisions, "hand_over") as handover,
              mock.patch.object(reviews, "reviewer_engine", return_value="claude")):
            for flags in ({"by_orch": True}, {"from_orch": True}, {"from_agent": "T2"},
                          {"from_thread": "T2"}, {"reviewLevel": "deep"}):
                msg = {"id": "m1", "thread": "T1", **flags}
                self.assertIsNone(reviews.spawn_review("T1", msg, "quality"))
                self.assertEqual(msg["state"], "answered")
            new.assert_not_called()
            self.assertEqual(handover.call_count, 5)
            self.assertEqual(self.t["reviewLimit"]["kind"], "quality")
            self.assertEqual(reviews.spawn_review("T1", {}, "quality"), "T10")
            new.assert_called_once()
        self.assertEqual(reviewgate.starts(self.t), 3)

    def test_deleted_authentication_guard_triggers_local_and_replay_security(self):
        with tempfile.TemporaryDirectory(dir=TMP) as repo:
            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout
            git("init", "-q", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            p = pathlib.Path(repo) / "app.py"
            p.write_text("if not authenticate(request):\n    raise PermissionError()\nwork()\n", encoding="utf-8")
            git("add", "app.py")
            git("commit", "-qm", "base")
            p.write_text("work()\n", encoding="utf-8")
            local = reviewgate.diff_of(repo, "HEAD")
            replay = history.from_raw(git("diff", "-U0"), git("diff", "--numstat"))
            for d in (local, replay, reviewgate.merge([local, replay])):
                a = reviewgate.judge(d, "Tests pass")
                self.assertIn("auth-session", a["risks"])
                self.assertIn(("security", "deep"), a["reviews"])

    def test_the_last_start_cannot_be_taken_by_two_simultaneous_requests(self):
        import time
        self.t["gateStarts"] = 2

        def new_thread(*args, **kw):
            time.sleep(0.05)
            return "T10"

        with (mock.patch.object(reviewgate, "snapshot", return_value=self.seen),
              mock.patch.object(threads, "new_thread", side_effect=new_thread) as new,
              mock.patch.object(decisions, "hand_over") as handover,
              mock.patch.object(reviews, "reviewer_engine", return_value="claude"), ThreadPoolExecutor(2) as pool):
            futures = [pool.submit(reviews.spawn_review, "T1", {"by_orch": True, "reviewLevel": "deep"}, kind)
                       for kind in ("quality", "security")]
            results = [f.result(timeout=5) for f in futures]
            self.assertCountEqual(results, ["T10", None])
            new.assert_called_once()
            handover.assert_called_once()
        self.assertEqual(reviewgate.starts(self.t), 3)

    def test_pr_comparisons_keep_removed_guards_in_board_and_replay(self):
        response = {"files": [{"filename": "app.py", "additions": 0, "deletions": 2,
                               "patch": "@@ -1,2 +0,0 @@\n-if not authenticate(request):\n-    raise PermissionError()"}]}
        from board import ghcalls
        with (mock.patch.object(ghcalls, "json_call", return_value=response),
              mock.patch.object(history, "gh", return_value=json.dumps(response))):
            for d in (reviewgate.compare_prs("owner/repo", "a", "b"), history.compare("", "owner/repo", "a", "b")):
                self.assertIn("auth-session", dict(reviewgate.risks(d)))

    def test_replay_records_risks_for_manual_and_gated_passes_then_detects_network(self):
        for manual in (False, True):
            with self.subTest(manual=manual), tempfile.TemporaryDirectory(dir=TMP) as folder:
                data = pathlib.Path(folder)
                times = [f"2026-12-13T01:0{i}:00Z" for i in range(3)]
                state = {"threads": {"T1": {"cwd": str(data)}}, "messages": [
                    {"thread": "T1", "answer": "Tests pass", "answeredAt": "2026-12-13T00:59:00Z"}]}
                decs = [{"thread": "T1", "at": when, "gate": {}, "decision": "complete"} for when in times]
                for d in decs:
                    d["gate"] = {"why": "measured"}
                if manual:
                    state["threads"]["T9"] = {"kind": "review", "created": times[0], "reviewOf": "T1", "reviewKind": "security"}
                    decs.append({"thread": "T1", "at": times[1], "decision": "review-result", "from": "T9", "verdict": "ok"})
                (data / "decisions.jsonl").write_text("\n".join(json.dumps(x) for x in decs), encoding="utf-8")
                initial = {**self.d, "paths": ["policy.json"], "per_file": {"policy.json": 10}, "lines": 10,
                           "added_by": {"policy.json": "x = 1"}, "where": str(data)}
                changed = {**initial, "sig": "new", "added_by": {"policy.json": "server.listen(8000)"}}
                measures = data / "measures.json"
                measures.write_text(json.dumps({f"T1@{when}": changed if i == 2 else initial
                                                for i, when in enumerate(times)}), encoding="utf-8")
                output = io.StringIO()
                argv = ["replay", "--data", str(data), "--from", "2026-12-13", "--to", "2026-12-14",
                        "--cache", str(data / "cache"), "--measures", str(measures), "--list"]
                with (mock.patch.object(sys, "argv", argv), mock.patch.object(history, "load_state", return_value=state),
                      mock.patch.object(history.sys, "stdout", mock.Mock(wraps=output, reconfigure=mock.Mock()))):
                    history.main()
                self.assertIn("01:02 T1: old complete  -> new security full", output.getvalue())


if __name__ == "__main__":
    unittest.main()
