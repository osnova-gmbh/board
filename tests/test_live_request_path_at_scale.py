"""The live request path of a real board server on a 1,200-thread / 50,000-message board with a 40 MB decisions log.

Starts ``server.py`` (scripts/bench_live_board.py) on a seeded copy in the temp folder, with the zero-cost fixture
engine and no mocks of board code, and times what the page and probes ask for. Every git process the server
starts first waits 0.4 s and is logged (a `git` ahead of the real one on PATH): what a process start costs on a busy
Windows PC, where GET /api/health took 0.8-1.9 s because each probe ran `git status` and `git rev-parse @{u}`.

What is measured is the board's own work, never a busy machine's wall-clock time: a loaded runner stretches every
round trip, so a fixed wall-clock limit failed there without any change in the board.

- /api/health has a 50 ms CPU budget and may add at most 50 ms to the median round trip of a request the same server
  refuses at its first check. Under load we measure the median difference within pairs started together and bound the
  CPU tail. The Git shim checks that stale snapshots refresh in the background.
- /api/state, the first live-update frame (first paint), the page and a send: the server's own CPU time for each (its
  Server-Timing, the thread that answered) under 500 ms, at most 1 s for any one.
- Counted: health reads git status only in its background refreshes, and the page's files are read from git
  during the startup, never in a request.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from unittest.mock import patch

from fixtures.continuity.stand_in import make_python_cli

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import bench_live_board as bench

HEALTH_MS = 50.0          # what a health probe may add to the same moment's round trip of a request that does no work
# Wall-clock margin only: Windows CI xdist scheduling jitter on 2 vCPUs can add ~80 ms to a few samples. The server's
# own CPU (own["max"]) stays strictly under HEALTH_MS on every OS, and a probe blocked on git takes >= 400 ms
# (GIT_START_S), so 150 ms still fails any git-blocking regression.
HEALTH_WALL_MS = 150.0 if sys.platform == "win32" else HEALTH_MS
PAGE_MS = 500.0           # the server's own CPU time for a page request
GIT_START_S = 0.4
GIT_CACHE_AGE_S = 5.0


class LiveRequestPathAtScale(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-live-scale-"))
        data = cls.tmp / "data"
        cls.seeded = bench.seed(data, 1200, 50000, 40.0)
        git = shutil.which("git")
        cls.shim = bool(git)
        if git:
            folder = data / "git-shim"
            folder.mkdir()
            driver = folder / "driver.py"
            driver.write_text(
                "import pathlib, subprocess, sys, time\n"
                "folder = pathlib.Path(__file__).parent\n"
                "with (folder / 'calls.log').open('a', encoding='utf-8') as out:\n"
                "    out.write(f'{time.monotonic():.9f}\\t' + ' '.join(sys.argv[1:]) + '\\n')\n"
                "if 'status' in sys.argv[1:] and (folder / 'hold-status').exists():\n"
                "    (folder / 'status-started').touch()\n"
                "    deadline = time.monotonic() + 55\n"
                "    while (folder / 'hold-status').exists() and time.monotonic() < deadline:\n"
                "        time.sleep(0.05)\n"
                "    if (folder / 'hold-status').exists():\n"
                "        raise SystemExit('test did not release Git status')\n"
                f"time.sleep({GIT_START_S})\n"
                f"raise SystemExit(subprocess.call([{git!r}, *sys.argv[1:]]))\n",
                encoding="utf-8",
            )
            make_python_cli(folder, driver, name="git")
            with patch.dict(os.environ, PATH=str(folder) + os.pathsep + os.environ.get("PATH", "")):
                cls.board = bench.Board(data)
        else:
            cls.board = bench.Board(data)
        try:
            cls.calls_at_ready = cls._git_calls()
            cls.result = bench.measure(cls.board, rounds=5)
            cls.calls_after = cls._git_calls()
            if cls.shim:
                cls.held_git_probe = cls._probe_during_held_git(data / "git-shim")
        finally:
            cls.board.stop()

    @classmethod
    def _probe_during_held_git(cls, folder: pathlib.Path) -> dict:
        """A stale health snapshot must answer while a real Git refresh is still held."""
        _, cached_raw, _ = cls.board.get("/api/health", auth=False)
        cached = json.loads(cached_raw)
        if not cached["folder"]:
            raise AssertionError("the warm health snapshot has no checkout revision")
        hold = folder / "hold-status"
        with ThreadPoolExecutor(max_workers=1) as pool:
            hold.touch()
            try:
                time.sleep(GIT_CACHE_AGE_S + 0.5)
                probe = pool.submit(cls.board.get, "/api/health", auth=False)
                deadline = time.monotonic() + 20
                while not (folder / "status-started").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not (folder / "status-started").exists():
                    raise AssertionError("the stale health probe did not start a Git refresh")
                # Git's own timeout is ten seconds. An empty fallback after that timeout is not the cached reply.
                _, raw, _ = probe.result(timeout=5)
                health = json.loads(raw)
                if health["folder"] != cached["folder"]:
                    raise AssertionError("health did not return its cached checkout revision")
                return health
            finally:
                hold.unlink(missing_ok=True)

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
            self.assertLess(wall["median"], base["median"] + HEALTH_WALL_MS, (wall, base))
        self.assertLess(r["health_idle"]["p95"], r["baseline_idle"]["max"] + HEALTH_WALL_MS,
                        (r["health_idle"], r["baseline_idle"]))
        if self.shim:
            status_reads = self.git_calls_since_ready("status")
            # A slow suite can pass through more cache windows without refreshing on every request.
            timestamps = sorted(float(call.split("\t", 1)[0]) for call in status_reads)
            self.assertGreaterEqual(len(timestamps), 2, status_reads)
            for earlier, later in pairwise(timestamps):
                self.assertGreaterEqual(later - earlier, GIT_CACHE_AGE_S, timestamps)
            self.assertIs(self.held_git_probe["ok"], True)

    def test_health_stays_fast_while_the_page_state_is_built_in_parallel(self) -> None:
        r, base = self.result["health_under_load"], self.result["baseline_under_load"]
        paired = self.result["health_under_load_overhead"]
        self.assertEqual(paired["n"], r["n"])
        self.assertLess(paired["median"], HEALTH_MS, (paired, r, base))
        # A descheduled client or worker can inflate the wall-time tail independently of the server's own work.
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
