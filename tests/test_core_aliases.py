"""board/core/: the moved modules keep their old names as the very same module, also when many threads import them at once.

Each check runs a fresh `python -I` on its own BOARD_DATA, so nothing of the board is loaded before it starts.
Run:  python -I tests/test_core_aliases.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
MOVED = ("app", "cli", "config", "payload", "quiet", "web")

PROBE = r"""
import importlib, json, sys, threading
sys.path.insert(0, sys.argv[1])
moved = json.loads(sys.argv[2])
names = [n for m in moved for n in (f"board.{m}", f"board.core.{m}")]
start = threading.Barrier(len(names) * 2)
got, errors = {}, []

def load(name):
    try:
        start.wait(10)
        got.setdefault(name, set()).add(id(importlib.import_module(name)))
    except BaseException as e:
        errors.append(f"{name}: {type(e).__name__}: {e}")

threads = [threading.Thread(target=load, args=(n,)) for n in names * 2]
for t in threads:
    t.start()
for t in threads:
    t.join(60)
same = {m: len(got.get(f"board.{m}", set()) | got.get(f"board.core.{m}", set())) == 1 for m in moved}
import board
print(json.dumps({"errors": errors, "same": same, "alive": sum(t.is_alive() for t in threads),
                  "attr": {m: getattr(board, m) is sys.modules[f"board.core.{m}"] for m in moved}}))
"""


class CoreAliases(unittest.TestCase):
    def test_old_and_new_names_are_one_module_under_concurrent_import(self):
        with tempfile.TemporaryDirectory(prefix="board-core-alias-") as data:
            env = {**os.environ, "BOARD_DATA": data, "BOARD_SETTINGS": str(pathlib.Path(data) / "none.json")}
            p = subprocess.run([sys.executable, "-I", "-c", PROBE, str(HERE), json.dumps(MOVED)], capture_output=True,
                               text=True, timeout=120, env=env, cwd=data)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        seen = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(seen["errors"], [])
        self.assertEqual(seen["alive"], 0)
        self.assertEqual(seen["same"], {m: True for m in MOVED})
        self.assertEqual(seen["attr"], {m: True for m in MOVED})

    def test_the_root_launcher_and_the_module_cli_still_start(self):
        with tempfile.TemporaryDirectory(prefix="board-core-alias-") as data:
            env = {**os.environ, "BOARD_DATA": data}
            cli = subprocess.run([sys.executable, "-I", "-m", "board.cli", "--help"], capture_output=True, text=True,
                                 timeout=60, env=env, cwd=HERE)
            root = subprocess.run([sys.executable, "-I", "-c", "import runpy, sys; runpy.run_path(sys.argv[1], run_name='probe');"
                                   "import board.app, board.core.app; print(board.app is board.core.app)",
                                   str(HERE / "server.py")], capture_output=True, text=True, timeout=60, env=env, cwd=data)
        self.assertEqual(cli.returncode, 0, cli.stderr[-2000:])
        self.assertIn("usage: board", cli.stdout)
        self.assertEqual(root.returncode, 0, root.stderr[-2000:])
        self.assertEqual(root.stdout.strip().splitlines()[-1], "True")


if __name__ == "__main__":
    unittest.main()
