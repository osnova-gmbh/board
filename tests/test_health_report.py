"""scripts/health_report.py end to end: the real CLI run as a process against real temp folders and real JSONL files.

Covers --json and the text output, the .gemini footprint (present and missing), the housekeeping telemetry (present,
missing, damaged lines, kernel/pool metrics), disk pressure on a 2 TB drive, host memory, and that nothing is written.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = HERE / "scripts" / "health_report.py"
GIB = 1024 ** 3


def run_cli(data: pathlib.Path, gemini: pathlib.Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BOARD_DOTENV": "0"}
    env.pop("BOARD_DATA", None)
    return subprocess.run([sys.executable, "-I", str(SCRIPT), "--data", str(data), "--gemini-dir", str(gemini), *extra],
                          capture_output=True, text=True, timeout=120, env=env, cwd=str(HERE))


def snapshot(root: pathlib.Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


def write_jsonl(path: pathlib.Path, lines: list[object]) -> None:
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n", encoding="utf-8")


class HealthReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="health-report-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.gemini = self.root / "gemini"

    def report(self) -> dict:
        r = run_cli(self.data, self.gemini, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def make_gemini(self) -> None:
        a, c = self.gemini / "antigravity", self.gemini / "antigravity-cli"
        (a / "brain" / "x").mkdir(parents=True)
        c.mkdir(parents=True)
        (a / "one.bin").write_bytes(b"a" * 1000)
        (a / "brain" / "x" / "two.bin").write_bytes(b"b" * 2500)
        (c / "three.bin").write_bytes(b"c" * 500)

    def test_json_has_every_section_for_an_empty_setup(self) -> None:
        rep = self.report()
        self.assertTrue(rep["readOnly"])
        self.assertEqual(set(rep), {"generatedAt", "readOnly", "disk", "gemini", "memory", "housekeeping"})
        self.assertIn(rep["disk"]["level"], ("ok", "warn", "critical"))
        self.assertGreater(rep["disk"]["volumes"][0]["totalBytes"], 0)
        self.assertEqual(rep["gemini"]["totalBytes"], 0)
        self.assertEqual(rep["gemini"]["totalFiles"], 0)
        for p in rep["gemini"]["folders"].values():
            self.assertFalse(p["exists"])
        self.assertFalse(rep["housekeeping"]["found"])
        self.assertIsNone(rep["housekeeping"]["lastRunAt"])
        self.assertEqual(rep["housekeeping"]["jobs"], [])

    def test_text_output_for_an_empty_setup(self) -> None:
        r = run_cli(self.data, self.gemini)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"(?m)^Disk: (OK|WARN|CRITICAL) - ")
        self.assertIn("Gemini: 0 B in 0 file(s)", r.stdout)
        self.assertIn("antigravity: not present", r.stdout)
        self.assertIn("antigravity-cli: not present", r.stdout)
        self.assertRegex(r.stdout, r"(?m)^Memory: ")
        self.assertIn("Housekeeping: no run recorded (housekeeping.jsonl not found)", r.stdout)
        with self.assertRaises(ValueError):
            json.loads(r.stdout)

    def test_gemini_footprint_counts_bytes_and_files(self) -> None:
        self.make_gemini()
        rep = self.report()
        folders = rep["gemini"]["folders"]
        self.assertEqual((folders["antigravity"]["bytes"], folders["antigravity"]["files"]), (3500, 2))
        self.assertEqual((folders["antigravity-cli"]["bytes"], folders["antigravity-cli"]["files"]), (500, 1))
        self.assertEqual((rep["gemini"]["totalBytes"], rep["gemini"]["totalFiles"]), (4000, 3))
        text = run_cli(self.data, self.gemini).stdout
        self.assertIn("Gemini: 3.9 KB in 3 file(s)", text)
        self.assertIn("antigravity-cli: 500 B, 1 file(s)", text)

    def test_only_one_gemini_folder_present(self) -> None:
        (self.gemini / "antigravity-cli").mkdir(parents=True)
        (self.gemini / "antigravity-cli" / "h.txt").write_text("hello", encoding="utf-8")
        rep = self.report()
        self.assertFalse(rep["gemini"]["folders"]["antigravity"]["exists"])
        self.assertEqual(rep["gemini"]["folders"]["antigravity-cli"]["files"], 1)
        self.assertEqual(rep["gemini"]["totalBytes"], 5)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_gemini_symlinks_are_not_followed(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "big.bin").write_bytes(b"z" * 9999)
        (self.gemini / "antigravity").mkdir(parents=True)
        os.symlink(outside, self.gemini / "antigravity" / "link")
        os.symlink(outside / "big.bin", self.gemini / "antigravity" / "file-link")
        self.assertEqual(self.report()["gemini"]["totalBytes"], 0)

    def test_housekeeping_last_run_jobs_and_bytes(self) -> None:
        write_jsonl(self.data / "housekeeping.jsonl", [
            {"at": "2026-12-27T08:00:00+0000", "job": "old-job", "run": True, "summary": "did 1 action(s)", "error": "", "left": 0},
            {"at": "2026-12-29T09:00:00+0000", "job": "docker-prune", "action": {"do": "prune", "target": "x", "ok": True,
                                                                                  "freedBytes": 3 * GIB}},
            {"at": "2026-12-29T09:00:01+0000", "job": "docker-prune", "run": True, "summary": "did 1 action(s), 3.00 GB freed",
             "error": "", "left": 0},
            {"at": "2026-12-29T09:05:00+0000", "job": "temp-folders", "action": {"do": "remove", "target": "t", "ok": True,
                                                                                  "freedBytes": GIB // 2}},
            {"at": "2026-12-29T09:05:01+0000", "job": "temp-folders", "run": True, "summary": "did 1 action(s)", "error": "boom", "left": 2},
        ])
        h = self.report()["housekeeping"]
        self.assertTrue(h["found"])
        self.assertEqual(h["lastRunAt"], "2026-12-29T09:05:01+0000")
        self.assertEqual(h["jobs"], ["docker-prune", "temp-folders"])
        self.assertEqual(h["bytesReclaimed"], 3 * GIB + GIB // 2)
        self.assertEqual(h["errors"], ["temp-folders: boom"])
        text = run_cli(self.data, self.gemini).stdout
        self.assertIn("last run 2026-12-29T09:05:01+0000; jobs docker-prune, temp-folders; 3.5 GB reclaimed", text)
        self.assertIn("error: temp-folders: boom", text)

    def test_housekeeping_kernel_pool_metrics(self) -> None:
        write_jsonl(self.data / "housekeeping.jsonl", [
            {"at": "2026-12-29T10:00:00+0000", "job": "kernel-memory", "run": True, "summary": "did 0 action(s)", "error": "", "left": 0,
             "measured": {"nonPagedPoolBytes": 5 * GIB, "uptimeS": 7200}},
            {"at": "2026-12-29T10:00:01+0000", "job": "kernel-memory", "note": "The kernel's non-paged pool holds 5.0 GB"},
        ])
        h = self.report()["housekeeping"]
        self.assertEqual(h["nonPagedPoolBytes"], 5 * GIB)
        self.assertEqual(h["uptimeS"], 7200)
        self.assertIn("non-paged pool holds 5.0 GB", h["poolNote"])
        self.assertIn("kernel non-paged pool: 5.0 GB, up 2.0 h", run_cli(self.data, self.gemini).stdout)

    def test_housekeeping_skips_damaged_lines_and_handles_a_log_without_runs(self) -> None:
        write_jsonl(self.data / "housekeeping.jsonl", ["not json at all", "[1, 2]", '{"at": "2026-12-29T11:00:00+0000", "job": "x", "note": "n"}',
                                                      '{"truncated": '])
        h = self.report()["housekeeping"]
        self.assertTrue(h["found"])
        self.assertIsNone(h["lastRunAt"])
        self.assertEqual(h["bytesReclaimed"], 0)
        self.assertIn("Housekeeping: no run recorded", run_cli(self.data, self.gemini).stdout)

    def test_empty_housekeeping_file(self) -> None:
        (self.data / "housekeeping.jsonl").write_text("", encoding="utf-8")
        h = self.report()["housekeeping"]
        self.assertFalse(h["found"])
        self.assertIsNone(h["lastRunAt"])

    def test_missing_data_folder_is_not_created(self) -> None:
        missing = self.root / "no-such-data"
        r = run_cli(missing, self.gemini, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(self.gemini.exists())
        self.assertGreater(json.loads(r.stdout)["disk"]["volumes"][0]["totalBytes"], 0)

    def test_memory_matches_the_host(self) -> None:
        sys.path.insert(0, str(HERE))
        from board import hostmem
        mem = hostmem.memory()
        rep = self.report()["memory"]
        if mem is None:
            self.assertFalse(rep["readable"])
            self.assertEqual(rep["workers"], hostmem.MAX_DEFAULT_WORKERS)
            return
        self.assertTrue(rep["readable"])
        self.assertEqual(rep["totalBytes"], mem[0])
        self.assertEqual(rep["workers"], hostmem.default_workers(mem[0]))
        self.assertTrue(1 <= rep["workers"] <= hostmem.MAX_DEFAULT_WORKERS)
        self.assertLessEqual(rep["availableBytes"], rep["totalBytes"])
        self.assertEqual(rep["gbPerWorker"], hostmem.GB_PER_WORKER)
        self.assertIn(f"safe workers: {rep['workers']}", run_cli(self.data, self.gemini).stdout)

    def test_pressure_levels_on_a_two_terabyte_drive_and_a_small_disk(self) -> None:
        code = (
            "import json,sys,pathlib;sys.path.insert(0, sys.argv[1]);import health_report as h;G=1024**3;T=2048*G;S=150*G;"
            "print(json.dumps({'tb300':h.classify(300*G,T),'tb40':h.classify(40*G,T),'tb20':h.classify(20*G,T),"
            "'s30':h.classify(30*G,S),'s18':h.classify(18*G,S),'s6':h.classify(6*G,S)}))"
        )
        env = {**os.environ, "BOARD_DOTENV": "0", "BOARD_DATA": str(self.root / "scratch-data"), "PYTHONPATH": str(HERE)}
        r = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent)], capture_output=True, text=True, timeout=120, env=env, cwd=str(HERE))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]),
                         {"tb300": "ok", "tb40": "warn", "tb20": "critical", "s30": "ok", "s18": "warn", "s6": "critical"})

    def test_running_it_writes_nothing(self) -> None:
        self.make_gemini()
        write_jsonl(self.data / "housekeeping.jsonl", [{"at": "2026-12-29T09:00:01+0000", "job": "a", "run": True, "summary": "s"}])
        (self.data / "board.db").write_bytes(b"not touched")
        before = (snapshot(self.data), snapshot(self.gemini))
        for extra in ((), ("--json",)):
            self.assertEqual(run_cli(self.data, self.gemini, *extra).returncode, 0)
        self.assertEqual((snapshot(self.data), snapshot(self.gemini)), before)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["board.db", "housekeeping.jsonl"])

    def test_bad_option_exits_nonzero(self) -> None:
        r = run_cli(self.data, self.gemini, "--no-such-option")
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
