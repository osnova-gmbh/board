"""scripts/quota_report.py against a real SQLite board.db and a real board-settings.json: levels, usage, resets, the
supervisor reserve and the work parked on "quota-reset"; a subscription nobody read shows `unreported`, and the live
database is never written.
Run:  python -I tests/test_quota_report.py
"""
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board.db import SqliteBoardStore

SCRIPT = HERE / "scripts" / "quota_report.py"


def stamp(secs):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


class QuotaReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="board-quota-report-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.settings = self.tmp / "board-settings.json"

    def board(self, quota, threads=None, messages=None, settings=None):
        SqliteBoardStore(self.data / "board.db").write_state(
            {"threads": threads or {}, "messages": messages or [], "permissions": [], "quota": quota})
        self.settings.write_text(json.dumps({"continuity": {"enabled": True, "supervisor_reserve_pct": 70,
                                                            "supervisor_engine": "claude", **(settings or {})}}))

    def run_report(self, *extra):
        got = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.data), "--settings", str(self.settings), *extra],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout

    def report(self):
        return {r["subscription"]: r for r in json.loads(self.run_report("--json"))["subscriptions"]}

    def window(self, used, hours_to_reset):
        now = time.time()
        return {"five_hour": {"window": "five_hour", "used": used, "resets": stamp(now + hours_to_reset * 3600),
                              "status": "allowed", "at": stamp(now), "source": "stream"}}

    def test_levels_usage_and_unreported(self):
        self.board({"claude": self.window(82.0, 3), "codex": self.window(10.0, 2)})
        rows = self.report()
        self.assertEqual(rows["claude"]["level"], "yellow")
        self.assertEqual(rows["claude"]["usedPct"], 82.0)
        self.assertEqual(rows["claude"]["resetSource"], "live")
        self.assertAlmostEqual(rows["claude"]["hoursToReset"], 3, delta=0.1)
        self.assertEqual(rows["codex"]["level"], "green")
        for name in ("antigravity", "pi"):
            self.assertEqual(rows[name]["level"], "unreported")
            self.assertEqual(rows[name]["usedPct"], "unreported")
            self.assertEqual(rows[name]["burnSoon"], "unreported")
        text = self.run_report()
        self.assertIn("unreported", text)
        self.assertEqual([r.split()[0] for r in text.splitlines()[1:5]], ["antigravity", "claude", "codex", "pi"])

    def test_red_level_and_supervisor_reserve(self):
        self.board({"claude": self.window(96.0, 4)})
        data = json.loads(self.run_report("--json"))
        self.assertEqual(data["supervisor_reserve_pct"], 70)
        self.assertEqual(data["supervisor_engine"], "claude")
        rows = {r["subscription"]: r for r in data["subscriptions"]}
        self.assertEqual(rows["claude"]["level"], "red")
        self.assertTrue(rows["claude"]["supervisor"])
        self.assertFalse(rows["codex"]["supervisor"])
        self.assertIn("70% on claude", self.run_report().splitlines()[-1])

    def test_parked_work_counts_quota_reset_only(self):
        parked = {"status": "open", "parked": {"on": "quota-reset", "msg": "m1"}, "limit": {"rest": "quota-reset"}}
        other = {"status": "open", "parked": {"on": "review", "msg": "m2"}}
        msgs = [{"id": "m1", "thread": "T1", "state": "queued"}, {"id": "m2", "thread": "T2", "state": "queued"}]
        self.board({"claude": self.window(50.0, 1)}, {"T1": parked, "T2": other}, msgs)
        self.assertEqual(json.loads(self.run_report("--json"))["parkedWorkCount"], 1)
        self.assertIn("parked on quota-reset: 1", self.run_report())

    def test_read_only(self):
        self.board({"claude": self.window(50.0, 1)})
        db = self.data / "board.db"
        wal = self.data / "board.db-wal"
        before = (db.read_bytes(), wal.stat().st_size if wal.exists() else 0)
        self.run_report()
        self.assertEqual((db.read_bytes(), wal.stat().st_size if wal.exists() else 0), before)
        with closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)) as con:      # `with connect` alone keeps the file open: Windows then can't delete it
            self.assertTrue(con.execute("select count(*) from sqlite_master").fetchone()[0])

    def test_missing_database_fails(self):
        got = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.data)], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("no board.db", got.stderr)


if __name__ == "__main__":
    unittest.main()
