"""The pure modules of board/engines/ and the local runner programs import with no board runtime at all.

Each check starts a fresh `python -I` that installs an import hook refusing board.config, board.store, board.db and
board.threads (and tracing every other board module outside board/engines/), then imports the module. A module that
reaches for the board's settings, store or threads at import time fails here with the name it reached for.
Run:  python -I tests/test_engines_standalone_imports.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent

# Engine modules that load nothing of the board when imported (some reach the board lazily, inside a function call).
STANDALONE_ENGINE_MODULES = (
    "base", "caps", "cloudreceipts", "codex_paths", "events", "gate", "git", "handover", "host", "limits",
    "oneshot", "pricing", "quota", "text", "usage", "wording",
)
# Runner programs, started as `python -I board/runners/<name>.py`, that need only board/engines/ to start.
STANDALONE_RUNNERS = ("antigravity_cloud_runner", "codex_runner", "steer_runner")

BLOCKED = ("board.config", "board.core.config", "board.store", "board.db", "board.threads")

PROBE = r"""
import importlib, importlib.abc, json, sys
sys.path.insert(0, sys.argv[1])
blocked, target = json.loads(sys.argv[2]), sys.argv[3]
traced = []

class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target_=None):
        if name.startswith("board.") and not name.startswith(("board.engines", "board.runners")):
            traced.append(name)
            if name in blocked:
                raise ImportError(f"blocked board runtime module {name}", name=name)
        return None

sys.meta_path.insert(0, Guard())
importlib.import_module(target)
loaded = sorted(k for k in sys.modules if k.startswith("board.") and not k.startswith(("board.engines", "board.runners")))
print(json.dumps({"traced": traced, "loaded": loaded}))
"""


def probe(target: str) -> dict:
    with tempfile.TemporaryDirectory() as data:
        env = {"BOARD_DATA": data, "PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        r = subprocess.run([sys.executable, "-I", "-c", PROBE, str(HERE), json.dumps(BLOCKED), target],
                           capture_output=True, text=True, timeout=60, env=env, cwd=data)
    if r.returncode:
        raise AssertionError(f"importing {target} failed:\n{r.stderr[-2000:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


class EnginesImportStandalone(unittest.TestCase):
    def test_every_listed_module_exists(self):
        for name in STANDALONE_ENGINE_MODULES:
            self.assertTrue((HERE / "board" / "engines" / f"{name}.py").is_file(), name)
        for name in STANDALONE_RUNNERS:
            self.assertTrue((HERE / "board" / "runners" / f"{name}.py").is_file(), name)

    def test_pure_engine_modules_import_with_no_board_runtime(self):
        for name in STANDALONE_ENGINE_MODULES:
            with self.subTest(module=name):
                seen = probe(f"board.engines.{name}")
                self.assertEqual(seen, {"traced": [], "loaded": []},
                                 f"board/engines/{name}.py reaches the board runtime at import time")

    def test_local_runners_import_with_no_board_runtime(self):
        for name in STANDALONE_RUNNERS:
            with self.subTest(runner=name):
                seen = probe(f"board.runners.{name}")
                self.assertEqual(seen, {"traced": [], "loaded": []},
                                 f"board/runners/{name}.py reaches the board runtime at import time")

    def test_the_guard_refuses_a_board_runtime_module(self):
        """The probe is real: a module that imports the board's settings at import time is refused and reported."""
        with self.assertRaisesRegex(AssertionError, r"blocked board runtime module board\.(core\.config|config|db|store|threads)\b"):
            probe("board.cloudturns")

    def test_cloud_receipt_helpers_work_standalone(self):
        """The receipt names cloudturns and the relay agree on come from engines/cloudreceipts.py, with no board loaded."""
        code = (
            "import sys, pathlib, json; sys.path.insert(0, sys.argv[1]); from board.engines import cloudreceipts as c;"
            "g = c.guard_path(sys.argv[2], 'T1'); print(json.dumps({"
            "'guard': g.as_posix(), 'collected': c.collected(g, 'm1').as_posix(),"
            "'abandoned': c.abandoned_run(g, 'r1').as_posix(), 'ids': c.check_ids('x Check Cloud thread s-1 (message m-2) y'),"
            "'none': c.check_ids('nothing'), 'linked_missing': c.linked(g),"
            "'board': sorted(k for k in sys.modules if k.startswith('board.') and not k.startswith('board.engines'))}))")
        with tempfile.TemporaryDirectory() as data:
            r = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), data], capture_output=True, text=True,
                               timeout=60, cwd=data)
            self.assertEqual(r.returncode, 0, r.stderr)
            got = json.loads(r.stdout)
            root = pathlib.Path(data).as_posix()
        import hashlib
        h = lambda s: hashlib.sha256(s.encode()).hexdigest()
        self.assertEqual(got["guard"], f"{root}/cloud-requests/{h('T1')}")
        self.assertEqual(got["collected"], f"{root}/cloud-requests/collected/{h('T1')}-{h('m1')}.json")
        self.assertEqual(got["abandoned"], f"{root}/cloud-requests/abandoned/{h('T1')}-{h('r1')}")
        self.assertEqual(got["ids"], ["s-1", "m-2"])
        self.assertIsNone(got["none"])
        self.assertTrue(got["linked_missing"], "a path that cannot be read is never trusted")
        self.assertEqual(got["board"], [])

    def test_cloudturns_keeps_the_old_names_of_the_moved_helpers(self):
        sys.path.insert(0, str(HERE))
        from board import cloudturns
        from board.engines import cloudreceipts
        for name in ("CHECK", "NO_SESSION", "WAIT", "FULL_RECEIPT_KEEP_S", "COMPACT_BATCH", "collected", "abandoned_run"):
            self.assertIs(getattr(cloudturns, name), getattr(cloudreceipts, name), name)
        self.assertIs(cloudturns._hash, cloudreceipts.digest)
        self.assertIs(cloudturns._linked, cloudreceipts.linked)
        self.assertEqual(cloudturns.guard("T1"), cloudreceipts.guard_path(cloudturns.config.DATA, "T1"))


if __name__ == "__main__":
    unittest.main()
