"""The live request path of a real board server on a 1,200-thread / 50,000-message board with a 40 MB decisions log.

Starts ``server.py`` (scripts/bench_live_board.py) on a seeded copy in the temp folder, with the zero-cost fixture
engine and no mocks of board code, and times what the page and probes ask for. Every git process the server
starts first waits 0.4 s and is logged (a `git` ahead of the real one on PATH): what a process start costs on a busy
Windows PC, where GET /api/health took 0.8-1.9 s because each probe ran `git status` and `git rev-parse @{u}`.

What is measured is the board's own work, never a busy machine's wall-clock time: a loaded runner stretches every
round trip, so a fixed wall-clock limit failed there without any change in the board.

- /api/health has a 50 ms CPU budget and may add at most 50 ms to the median round trip of a request the same server
  refuses at its first check, measured before each probe. The Git shim checks that stale snapshots refresh in the
  background.
- /api/state, the first live-update frame (first paint), the page and a send: the server's own CPU time for each (its
  Server-Timing, the thread that answered) under 500 ms, at most 1 s for any one.
- Counted: health reads git status only in its background refreshes, and the page's files are read from git
  during the startup, never in a request.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixtures.continuity.stand_in import make_python_cli

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import bench_live_board as bench

HEALTH_MS = 50.0          # what a health probe may add to the same moment's round trip of a request that does no work
PAGE_MS = 500.0           # the server's own CPU time for a page request
GIT_START_S = 0.4


class LiveRequestPathAtScale(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-live-scale-"))
        data = cls.tmp / "data"
        cls.seeded = bench.seed(data, 1200, 50000, 40.0)
        git = shutil.which("git")
        cls.shim = bool(git)
        if os.name == "nt" and git:
            folder = data / "git-shim"
            folder.mkdir()
            driver = folder / "driver.py"
            driver.write_text(
                "import subprocess, sys, time\n"
                f"with open({str(folder / 'calls.log')!r}, 'a', encoding='utf-8') as out:\n"
                "    out.write(' '.join(sys.argv[1:]) + '\\n')\n"
                f"time.sleep({GIT_START_S})\n"
                f"raise SystemExit(subprocess.call([{git!r}, *sys.argv[1:]]))\n",
                encoding="utf-8",
            )
            make_python_cli(folder, driver, name="git")
            with patch.dict(os.environ, PATH=str(folder) + os.pathsep + os.environ.get("PATH", "")):
                cls.board = bench.Board(data)
        else:
            bench.SPAWN_DELAY = GIT_START_S if git else 0.0
            cls.board = bench.Board(data)
        try:
            cls.calls_at_ready = cls._git_calls()
            cls.result = bench.measure(cls.board, rounds=5)
            cls.calls_after = cls._git_calls()
        finally:
            cls.board.stop()
            bench.SPAWN_DELAY = 0.0

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _git_calls(cls) -> list[str]:
        log = cls.tmp / "data" / "git-shim" / "calls.log"
        try:
            return log.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    def test_seeded_board_has_the_live_size(self) -> None:
        self.assertEqual(self.seeded["threads"], 1201)
        self.assertEqual(self.seeded["messages"], 50000)
        self.assertGreaterEqual(self.seeded["decisions_mb"], 40.0)
        self.assertGreater(self.seeded["db_mb"], 60.0)

    def git_calls_since_ready(self, subcommand: str) -> list[str]:
        return [c for c in self.calls_after[len(self.calls_at_ready):] if f" {subcommand} " in f" {c} "]

    def test_health_answers_from_its_snapshot_without_waiting_for_git(self) -> None:
        r = self.result
        for sample in ("idle", "spaced"):
            wall, base, own = r[f"health_{sample}"], r[f"baseline_{sample}"], r[f"health_{sample}_cpu"]
            self.assertEqual(own["n"], wall["n"], own)
            self.assertLess(own["max"], HEALTH_MS, (own, wall, base))
            self.assertLess(wall["median"], base["median"] + HEALTH_MS, (wall, base))
        if self.shim:
            status_reads = self.git_calls_since_ready("status")
            # 30 idle probes and 3 spaced ones: only the background refreshes of stale snapshots run git
            self.assertLessEqual(len(status_reads), 4, status_reads)

    def test_health_stays_fast_while_the_page_state_is_built_in_parallel(self) -> None:
        r, base = self.result["health_under_load"], self.result["baseline_under_load"]
        self.assertLess(r["median"], base["median"] + HEALTH_MS, (r, base))
        # A descheduled client or worker can inflate an individual round trip independently of Board work.
        own = self.result["health_under_load_cpu"]
        self.assertEqual(own["n"], r["n"])
        self.assertLess(own["p95"], HEALTH_MS, (own, r, base))

    def test_page_state_first_paint_page_and_send_stay_under_budget(self) -> None:
        r = self.result
        for key in ("state", "state_lazy", "first_event", "page", "board.js", "board.css", "login", "send"):
            with self.subTest(key=key):
                own = r[key + "_cpu"]
                self.assertEqual(own["n"], r[key]["n"], (key, own))         # every response said its own work
                self.assertLess(own["median"], PAGE_MS, (key, own, r[key]))
                self.assertLess(own["max"], 2 * PAGE_MS, (key, own, r[key]))
        self.assertLess(r["page_cpu"]["max"], PAGE_MS, r["page_cpu"])
        if self.shim:
            # the first page load after a start reads its files from git: warmed during the startup, never in the request
            self.assertTrue(any(" cat-file " in f" {c} " for c in self.calls_at_ready), self.calls_at_ready)
            self.assertEqual(self.git_calls_since_ready("cat-file"), [])

if __name__ == "__main__":
    unittest.main()
