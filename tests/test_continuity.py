"""Continuity (board/continuity.py): each engine's account notices are read as such, from real samples, and a run
that ends at one moves to the next engine of the user's order. No engine and no agent is ever run here.
Run:  python -I tests\\test_continuity.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continuity-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, continuity, decider, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

FIXTURES = HERE / "tests" / "fixtures" / "continuity"
DOT = chr(0xB7)
NOTICE = f"You've hit your 5-hour limit {DOT} resets 4:30am (Europe/Berlin)"


def fixtures():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURES.glob("*.json"))}


class Detection(unittest.TestCase):
    def test_every_engine_has_a_fixture_for_its_limit(self):
        have = {(f["engine"], f["kind"]) for f in fixtures().values()}
        for engine in ("claude", "cloud", "codex", "pi", "antigravity"):
            self.assertIn((engine, "limit") if engine != "pi" else (engine, "quota"), have)

    def test_each_fixture_is_read_as_its_kind(self):
        for name, f in fixtures().items():
            with self.subTest(name):
                self.assertEqual(continuity.classify(f["engine"], f["text"]).get("kind", ""), f["kind"])

    def test_a_notice_is_one_engines_own(self):
        pi = fixtures()["pi-quota"]["text"]
        self.assertEqual(continuity.classify("claude", pi), {})       # "402:" means nothing from Claude

    def test_the_reset_is_kept(self):
        s = continuity.classify("codex", fixtures()["codex-limit"]["text"])
        self.assertEqual(s["when"], "Dec 10th, 2026 10:40 AM")
        s = continuity.classify("pi", fixtures()["pi-limit"]["text"])
        self.assertTrue(s["until"] > store.now())
        self.assertEqual(continuity.classify("claude", NOTICE)["when"], "4:30am (Europe/Berlin)")

    def test_a_long_report_is_never_a_notice(self):
        self.assertEqual(continuity.classify("claude", NOTICE + " and more" * 100), {})


class Failover(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.t = {"title": "fix the parser", "cwd": str(TMP), "engine": "claude", "ccid": "", "status": "working",
                  "run": "running", "options": []}
        store.state["threads"]["T1"] = self.t
        self.started = []
        self.cfg = {"enabled": True, "order": {"work": ["claude", "codex", "pi"]}, "wait_minutes": 0}
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg))),
                                (agents, "engine_missing", lambda e: ""),
                                (config, "setting", lambda name, default=None: self.cfg if name == "continuity" else default)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def message(self):
        m = {"id": "m1", "thread": "T1", "text": "Fix the parser.", "at": store.now(), "state": "running",
             "startedAt": store.now()}
        store.state["messages"].append(m)
        return m

    def run_ends(self, msg, result):
        runs.tail = lambda path, pid: iter([json.dumps({"type": "result", "result": result, "is_error": True})])
        store.procs["T1"] = object()
        runs.read_run("T1", msg, 0, TMP / "none.jsonl")

    def test_a_claude_limit_moves_the_thread_to_codex_and_starts_the_same_message(self):
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "codex")
        self.assertEqual(self.started, [("T1", msg)])
        self.assertEqual(msg["failoverFrom"], "claude")
        self.assertNotIn("limit", self.t)
        self.assertEqual(continuity.row_note(self.t), "moved from claude to codex: usage limit")
        self.assertEqual(continuity.count(store.state), {"claude>codex": 1})
        self.assertIn("failover", [d["decision"] for d in store.recent_decisions("T1", n=50)])

    def test_a_reset_within_the_wait_is_waited_for(self):
        self.cfg["wait_minutes"] = 24 * 60
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "claude")
        self.assertIn("limit", self.t)
        self.assertEqual(self.started, [])

    def test_turned_off_it_waits_as_before(self):
        self.cfg["enabled"] = False
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual((self.t["engine"], self.started), ("claude", []))
        self.assertIn("limit", self.t)

    def test_the_last_engine_in_line_waits(self):
        self.t["engine"] = "pi"
        msg = self.message()
        self.run_ends(msg, "the run ended with an error: You have hit your ChatGPT usage limit (plus plan). Try again in ~254 min.")
        self.assertEqual((self.t["engine"], self.started), ("pi", []))

    def test_a_spent_pi_quota_moves_on_too(self):
        self.cfg["order"]["work"] = ["pi", "codex"]
        self.t["engine"] = "pi"
        msg = self.message()
        self.run_ends(msg, fixtures()["pi-quota"]["text"])
        self.assertEqual(self.t["engine"], "codex")
        self.assertEqual(continuity.row_note(self.t), "moved from pi to codex: quota spent")

    def test_the_orchestrator_and_reviews_are_left_out(self):
        self.t["kind"] = "review"
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "claude")

    def test_an_engine_that_is_still_out_is_skipped(self):
        later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        self.t["failovers"] = [{"from": "codex", "to": "claude", "until": later}]
        msg = self.message()
        self.run_ends(msg, NOTICE)
        self.assertEqual(self.t["engine"], "pi")


if __name__ == "__main__":
    unittest.main()
