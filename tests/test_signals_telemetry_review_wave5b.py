"""Wave 5B contracts on throwaway state, real git trees and the board HTTP handler."""
import concurrent.futures
import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-wave5b-"))
os.environ["BOARD_DATA"] = str(TMP)
# the examples apply, never the settings of the checkout the test runs in (a board with Codex out of its order
# made the reviewer pairing and the vendor fallback fail there)
os.environ["BOARD_SETTINGS"] = str(TMP / "no-settings.json")
sys.path.insert(0, str(ROOT))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, generations, orch, periods, quality, reviewgate, reviews, runs, stats, store, usage, web

assert config.DATA == TMP


class Signals(unittest.TestCase):
    def setUp(self):
        store.state.update(threads={}, messages=[], reviewClaims={})
        quality.LEDGER.unlink(missing_ok=True)

    def test_instructions(self):
        rules = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        pointer = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("AGENTS.md", pointer)
        self.assertEqual(len(pointer.splitlines()), 5)
        self.assertLess(len(rules.split()), 350)
        self.assertIn("tests/browser/test_ui_e2e.py", rules)
        self.assertNotRegex(rules, r"(?i)\d+\s*(ms|kb|seconds|threads)\b")

    def test_generation_start(self):
        first = generations.fingerprint()
        self.assertEqual(first, generations.fingerprint())
        usage.record_start("T1", "run", {"cwd": str(TMP), "engine": "claude"})
        start = json.loads(usage.LEDGER.read_text().splitlines()[-1])
        row = json.loads(generations.LEDGER.read_text().splitlines()[-1])
        self.assertEqual(start["gen"], first["gen"])
        self.assertGreater(row.pop("at"), 0)
        self.assertEqual(row, first)

    def test_quality_windows_and_http(self):
        self.assertNotIn("Quality (7d)", orch.board_view())
        now = time.time()
        quality.record(at=now - 8 * 86400, canary=False, coldLoadMs=999)
        quality.record(at=now - 20, mutationKillRate=.8, realTestRatio=.9, ciRedMinutes=4, revertHotfixRate24h=.1,
                       coldLoadMs=100, ssePayloadKB=20, warmStatsMs=10, canary=True, costPerCleanMergedPR=3)
        quality.record(at=now - 10, canary=False, coldLoadMs=200, ciRedMinutes=2, costPerCleanMergedPR=5)
        with self.assertRaises(ValueError):
            quality.record(realTestRatio=1.5)
        self.assertEqual(len(quality.LEDGER.read_text().splitlines()), 3)
        summary = quality.summary()
        self.assertEqual(summary["coldLoadMs"], 150)
        self.assertEqual(summary["ciRedMinutes"], 6)
        self.assertEqual(summary["costPerCleanMergedPR"], 4)
        self.assertEqual(summary["canaryPassRate"], .5)
        self.assertEqual(stats.report()["quality"], summary)
        self.assertEqual(periods.period(now - 15, now)["total"]["coldLoadMs"], 200)
        self.assertEqual(orch.board_view().count("Quality (7d)"), 1)
        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
            worker = threading.Thread(target=server.serve_forever, args=(.01,))
            worker.start()
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request("GET", "/api/stats/quality", headers={"Host": f"127.0.0.1:{config.PORT}",
                                                                  "Cookie": f"{web.COOKIE}={config.SESSION}"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                body = json.load(response)
                self.assertIn("metrics", body.pop("scorecard")["current"])
                self.assertEqual(body, summary)
            finally:
                conn.close()
                server.shutdown()
                worker.join()

    def test_pairing_and_skills(self):
        with patch.object(reviews, "review_ready", side_effect=lambda e: e in {"claude", "codex"}):
            self.assertEqual(reviews.reviewer_engine({"engine": "claude"}), "codex")
            self.assertEqual(reviews.reviewer_engine({"engine": "codex", "cloud": True}), "claude")
            self.assertIn(reviews.reviewer_engine({"engine": "antigravity"}), ("codex", "claude"))
        self.assertIn("antigravity", reviewgate.TIERS)
        with patch.object(pathlib.Path, "home", return_value=TMP):
            self.assertEqual(reviews.skill_path("security"), TMP / ".agents/skills/audit-security/SKILL.md")

    def work(self):
        t = {"id": "T1", "title": "test", "cwd": str(TMP), "repo": "org/test", "engine": "claude", "run": "idle"}
        store.state["threads"]["T1"] = t
        store.state["messages"].append({"thread": "T1", "state": "answered", "answer": "done", "id": "w1", "text": "task"})
        return t

    def test_atomic_review_and_reuse(self):
        t = self.work()
        barrier = threading.Barrier(6)

        def trigger(_):
            barrier.wait(timeout=10)
            return reviews.spawn_review("T1", {"reviewLevel": "deep"}, "quality")

        with patch.object(runs, "start_run") as launch, concurrent.futures.ThreadPoolExecutor(6) as pool:
            children = set(pool.map(trigger, range(6)))
            self.assertEqual(len(children), 1)
            child = children.pop()
            self.assertEqual(reviewgate.starts(t), 1)
            self.assertEqual(len(store.state["reviewClaims"]), 1)
            reviews.deliver_review("T1", child, "quality", {"verdict": "ok", "answer_id": "a"}, "ok", False)
            self.assertEqual(reviews.spawn_review("T1", {"reviewLevel": "deep"}, "quality"), child)
            self.assertNotIn("waitingReview", t)
            t["gateStarts"] = reviewgate.MAX_REVIEWS
            self.assertFalse(reviews.spawn_review("T1", {"reviewLevel": "deep"}, "security"))
            launch.assert_called_once()

    def test_quota_retry_prefers_another_vendor_and_keeps_one_start(self):
        t = self.work()
        with patch.object(runs, "start_run"), patch.object(reviews, "review_ready", return_value=True):
            child = reviews.spawn_review("T1", {"reviewLevel": "deep"}, "quality")
            rt = store.state["threads"][child]
            msg = store.state["messages"][-1]
            tried = [rt["engine"]]
            for _ in range(3):
                msg.update(state="failed")
                with store.lock:
                    self.assertTrue(reviews.engine_fallback(child, rt, msg, {}, rt["engine"]))
                self.assertNotIn(rt["engine"], tried)
                tried.append(rt["engine"])
            self.assertEqual(set(tried[:-1]), {"claude", "codex", "antigravity"})
            self.assertEqual(tried[-1], "pi")
            self.assertEqual(reviewgate.starts(t), 1)

    def test_stop_survives_duplicate_and_late_reply(self):
        t = self.work()
        with patch.object(runs, "start_run"):
            child = reviews.spawn_review("T1", {}, "quality")
            stop = {"verdict": "stop", "must_fix": "repair the calculation", "answer_id": "first"}
            for reply in [stop, stop, {"verdict": "ok", "answer_id": "late"}]:
                reviews.deliver_review("T1", child, "quality", reply, reply["verdict"], False)
        self.assertEqual(t["reviewFix"]["quality"]["must"], stop["must_fix"])
        self.assertNotIn("reviewOk", t)
        self.assertEqual(sum(m.get("reviewFix") == child for m in store.state["messages"]), 1)

    def test_security_waits_for_green(self):
        self.work()
        for number, ci in enumerate(("red", "pending", "unknown"), 1):
            diff = {"sig": str(number), "pr": "42", "repo": "org/test", "files": 1, "paths": ["auth.py"], "ci": ci}
            with patch.object(reviewgate, "work_of", return_value=diff), patch.object(runs, "start_run") as launch:
                child = reviews.spawn_review("T1", {"reviewLevel": "deep"}, "security")
                self.assertEqual(store.state["threads"][child]["startWhen"]["conds"], [{"pr": "org/test#42", "is": "green"}])
                launch.assert_not_called()

    def test_provenance_and_content(self):
        t = self.work()
        repo = TMP / "repo"
        repo.mkdir()

        def git(*args):
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in ("GIT_SSL_CAINFO",)}
            env["GIT_CEILING_DIRECTORIES"] = str(TMP)
            subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo), *args], check=True, capture_output=True, env=env)

        git("init", "-b", "main")
        git("-c", "user.name=Board", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "base")
        for branch in ("mine", "theirs"):
            git("worktree", "add", "-b", branch, str(TMP / branch))
        t.update(cwd=str(repo), branch="mine")
        store.state["messages"][0]["answer"] = "refer to theirs"
        path = TMP / "mine" / "change.py"
        path.write_text("a = 1")
        before = reviewgate.work_of("T1", t)
        self.assertEqual(pathlib.Path(before["where"]).resolve(), path.parent.resolve())
        path.write_text("a = 2")
        self.assertNotEqual(reviewgate.snapshot_digest(before), reviewgate.snapshot_digest(reviewgate.work_of("T1", t)))
        self.assertEqual(reviewgate.snapshot_digest({"paths": ["b", "a"]}), reviewgate.snapshot_digest({"paths": ["a", "b"]}))


if __name__ == "__main__":
    unittest.main()
