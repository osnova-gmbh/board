"""The cloud relay must start even while Board is persisting state."""
import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class CloudRunnerStartup(unittest.TestCase):
    def test_import_while_board_has_writer(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as data:
            db = sqlite3.connect(pathlib.Path(data) / "board.db")
            try:
                db.execute("BEGIN IMMEDIATE")
                result = subprocess.run(
                    [sys.executable, "-I", "-c",
                     "import runpy,sys; runner=runpy.run_path('board/runners/codex_cloud_runner.py'); "
                     "assert 'state' not in vars(sys.modules.get('board.store') or sys); "   # board.db's package at most, not loaded
                     "assert runner['_is_active_turn_refusal']('Error: remote thread already has an active turn')"],
                    cwd=root, env={**os.environ, "BOARD_DATA": data}, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                db.close()

    def test_busy_claim_retries_before_single_launch(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as data:
            env = {**os.environ, "BOARD_DATA": data}
            folder = pathlib.Path(data)
            subprocess.run([sys.executable, "-c",
                            "from board import cloudturns,store; print(cloudturns.guard('T1'))"],
                           cwd=root, env=env, check=True, capture_output=True)
            guard = folder / "cloud-requests" / hashlib.sha256(b"T1").hexdigest()
            cfg = folder / "run.json"
            cfg.write_text(json.dumps(dict(thread="T1", message="m", run="r", request_guard=str(guard),
                                           stop_file=str(folder / "stop"), cwd=data, codex=str(folder / "absent"))))
            db = sqlite3.connect(folder / "board.db")
            try:
                db.execute("BEGIN IMMEDIATE")
                with subprocess.Popen([sys.executable, "-I", "board/runners/codex_cloud_runner.py", str(cfg)],
                                      cwd=root, env=env, text=True, stdout=subprocess.PIPE) as proc:
                    try:
                        assert proc.stdout is not None
                        self.assertEqual(json.loads(proc.stdout.readline())["type"], "board.claim-wait")
                        db.rollback()
                        output, _ = proc.communicate(timeout=15)
                        self.assertIn("WinError 2" if os.name == "nt" else "absent", output)
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM runs WHERE kind='guard'").fetchone()[0], 1)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            finally:
                db.close()
