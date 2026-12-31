"""The usage windows an agent CLI reports and the arithmetic on them (board/engines/quota.py): pure functions, read here
without a board, a data folder or a lock. board/quota.py keeps the readings and re-exports these under its old names.
Run:  python -I tests/test_engine_quota.py
"""
import ast
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from agent_engines import quota as shared_quota

from board.engines import quota as q
from board.engines.limits import stamp

NOW = 1_800_000_000.0


class Reading(unittest.TestCase):
    def test_claude_event_keeps_each_unified_window_and_the_named_one_wins(self):
        ev = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.82, "resetsAt": NOW + 600,
            "unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": NOW},
                               "seven_day": {"utilization": 0.3, "resets_at": (NOW + 9000) * 1000}}}}
        rows = {r["window"]: r for r in q.samples(ev)}
        self.assertEqual(rows["seven_day"]["used"], 30.0)
        self.assertEqual(rows["seven_day"]["resets"], NOW + 9000)           # milliseconds read as seconds
        self.assertAlmostEqual(rows["five_hour"]["used"], 82.0)
        self.assertEqual((rows["five_hour"]["status"], rows["five_hour"]["resets"]), ("allowed_warning", NOW + 600))
        self.assertEqual(q.samples({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}),
                         [{"window": "unified", "used": None, "resets": 0.0, "status": "rejected"}])

    def test_codex_token_count_and_app_server_limits(self):
        tc = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 41, "window_minutes": 300, "resets_in_seconds": 120},
            "secondary": {"used_percent": "bad"}}}}
        self.assertEqual(q.samples(tc, now=NOW), [{"window": "300m", "used": 41.0, "resets": NOW + 120}])
        app = {"method": "account/rateLimits/updated", "params": {"rateLimitsByLimitId": {"codex": {
            "secondary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": "2027-01-01T00:00:00+00:00"}}}}}
        self.assertEqual(q.samples(app), [{"window": "10080m", "used": 7.0, "resets": 1798761600.0}])
        self.assertEqual(q.samples("not a line"), [])
        self.assertEqual(q.samples({"type": "assistant"}), [])

    def test_agy_usage_rows_and_failed_status(self):
        data = {"quotas": {"flash": {"remaining_fraction": 0.25, "reset_time": NOW},
                           "pro": {"remaining_percent": 90}, "odd": {"remaining_fraction": 2}}}
        self.assertEqual(q.agy_samples(data), [{"window": "flash", "used": 75.0, "resets": NOW},
                                               {"window": "pro", "used": 10.0, "resets": 0.0}])
        self.assertEqual(q.agy_samples({"status": "ERROR", "quotas": data["quotas"]}), [])

    def test_numbers_and_resets_tolerate_garbage(self):
        self.assertIsNone(q.num("nan"))
        self.assertIsNone(q.num(""))
        self.assertEqual(q.epoch("2027-01-01T00:00:00"), 0.0)                 # no zone: not a reset
        self.assertEqual(q.epoch(None), 0.0)


class Judging(unittest.TestCase):
    def test_live_drops_reset_windows_and_marks_stale_ones_held(self):
        box = {"gone": {"used": 99, "resets": stamp(NOW - q.MARGIN_SECS), "at": stamp(NOW - 60)},
               "fresh": {"used": 50, "resets": stamp(NOW + 600), "at": stamp(NOW - 60), "pctPerHour": 3},
               "old": {"used": 70, "resets": "", "at": stamp(NOW - q.HOLD_SECS - 60), "pctPerHour": 3},
               "noise": "x"}
        got = q.live(box, NOW, 300)
        self.assertEqual(sorted(got), ["fresh", "old"])
        self.assertEqual((got["fresh"]["stale"], got["fresh"]["confidence"], got["fresh"]["pctPerHour"]), (False, "measured", 3))
        self.assertEqual((got["old"]["stale"], got["old"]["held"]), (True, False))
        self.assertNotIn("pctPerHour", got["old"])

    def test_levels_from_the_most_used_window(self):
        self.assertEqual([q.window_rank({"used": u}, 80, 95) for u in (10, 80, 95)], [0, 1, 2])
        self.assertEqual(q.window_rank({"status": "rejected"}, 80, 95), 2)
        stale = {"w": {"used": 99, "stale": True, "held": True, "resets": "x"}}
        self.assertEqual(q.level_of("claude", stale, 80, 95), "yellow")      # a stale Claude reading: Yellow at most
        self.assertEqual(q.level_of("codex", stale, 80, 95), "green")
        self.assertEqual(q.level_of("codex", stale, 80, 95, hold=True), "red")

    def test_burn_rate_and_minutes_to_red(self):
        self.assertEqual(q.burn_rate(60, 50, 1800, 95), {"pctPerHour": 20.0, "estMinutesToRed": 105.0})
        self.assertEqual(q.burn_rate(50, 50, 600, 95), {"pctPerHour": 0.0})

    def test_spare_allowance_needs_every_window_measured(self):
        current = {"a": {"used": 40, "resets": NOW + 3600}, "b": {"used": 60, "resets": NOW + 7200}}
        self.assertEqual(q.spare(current, NOW, None), {"unusedPct": 40, "measured": True, "fullResetHours": 2.0,
                                                       "estimated": False})
        self.assertEqual(q.spare(current, NOW, NOW + 36000)["estimated"], True)
        stale = dict(current, b=dict(current["b"], stale=True))
        self.assertIsNone(q.spare(stale, NOW, None)["unusedPct"])
        self.assertIsNone(q.spare({"a": {"used": 1, "resets": NOW - 1}}, NOW, None)["fullResetHours"])
        self.assertIsNone(q.spare({}, NOW, NOW + 60)["fullResetHours"])

    def test_imports_nothing_of_the_board(self):
        # board/engines/quota.py re-exports agent_engines.quota, where the implementation lives
        board_tree = ast.parse((HERE / "board/engines/quota.py").read_text(encoding="utf-8"))
        self.assertEqual([n.module for n in ast.walk(board_tree) if isinstance(n, (ast.Import, ast.ImportFrom))],
                         ["agent_engines.quota"])
        tree = ast.parse(pathlib.Path(shared_quota.__file__).read_text(encoding="utf-8"))
        rel = sorted(n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level)
        self.assertEqual(rel, ["caps", "limits"])                              # its siblings in agent_engines only
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                          and any(a.name.startswith("board") for a in n.names)])
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("board")])


if __name__ == "__main__":
    unittest.main()
