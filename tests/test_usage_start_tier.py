"""The service tier a run asked for, in the usage log's start row, written by the real writer into a real file."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = r'''
import json, sys
from board import runs, usage
for name, runner, cfg, cloud in json.loads(sys.argv[1]):
    facts = runs.launch_facts(["python", runner, "run.json"], cfg)
    usage.record_start("T5", name, {"id": "T5", "cloud": cloud}, **facts)
'''
RUNS = [
    ("ultrafast", "codex_runner.py", {"codex": "codex", "model": "m", "effort": "high", "tier": "ultrafast"}, False),
    ("priority", "codex_runner.py", {"codex": "codex", "model": "m", "effort": "high", "tier": "priority"}, False),
    ("none", "codex_runner.py", {"codex": "codex", "model": "m", "effort": "high"}, False),
    ("empty", "codex_runner.py", {"codex": "codex", "model": "m", "effort": "high", "tier": ""}, False),
    ("cloud", "codex_cloud_runner.py", {"model": "m"}, True),
    ("claude", "cloud_runner.py", {"model": "m"}, True),
]


class StartRowTier(unittest.TestCase):
    def test_every_codex_start_row_names_its_requested_tier_and_other_engines_name_none(self):
        with tempfile.TemporaryDirectory() as data:
            env = {**os.environ, "BOARD_DATA": data, "PYTHONPATH": str(ROOT)}
            subprocess.run([sys.executable, "-c", SCRIPT, json.dumps(RUNS)], env=env, cwd=data, check=True, timeout=60)
            text = (Path(data) / "usage.jsonl").read_text(encoding="utf-8")
        rows = {r["run"]: r for r in map(json.loads, text.splitlines())}
        self.assertEqual({k: r.get("serviceTier") for k, r in rows.items()},
                         {"ultrafast": "ultrafast", "priority": "priority", "none": "normal", "empty": "normal",
                          "cloud": "normal", "claude": None})
        self.assertEqual((rows["cloud"]["engine"], rows["cloud"]["where"]), ("codex", "cloud"))

    def test_a_start_row_from_before_the_field_still_loads(self):
        old = {"ev": "start", "run": "r1", "thread": "T1", "at": 1.0, "engine": "codex", "model": "m", "effort": "high",
               "where": "local", "cwd": "", "repo": "x", "kind": "work"}
        code = "import json; from board import usage; runs, _ = usage.load(); print(json.dumps(runs))"
        with tempfile.TemporaryDirectory() as data:
            (Path(data) / "usage.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
            env = {**os.environ, "BOARD_DATA": data, "PYTHONPATH": str(ROOT)}
            done = subprocess.run([sys.executable, "-c", code], env=env, cwd=data, check=True, timeout=60,
                                  capture_output=True, text=True)
        loaded = json.loads(done.stdout.splitlines()[-1])
        self.assertEqual(loaded["r1"]["engine"], "codex")
        self.assertNotIn("serviceTier", loaded["r1"])


if __name__ == "__main__":
    unittest.main()
