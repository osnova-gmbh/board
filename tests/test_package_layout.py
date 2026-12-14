"""Old imports and packaged helpers share one module, including patched state."""
import os
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
MOVED = {"core":["actors","fence","shapes","textrules","cleanup","periods","stats","statscache","tokenstats","usage","config","store","ghcalls"],"authority":["drivers","peers","useronly","ownbranches","grants","classifier","policy","permissions"],"surface":["filelinks","remote","app","web","payload","pagefiles","relay","statsview"],"orchestration":["effective","looking","orders","reader","told","quiet","decider","summaries","holds","waits","startwhen","limits","continuity","selfupdate","ciwatch","adopt","batches","bulk","clearcheck","discard","events","followups","runsettings","reviewgate","reviews","rounds","brakes","buttons","decisions","probes","steps","status","cloud","cloudmerge","threads","prompts","orch","intake","runs"],"engines":["agents","steer"]}



class CompatibilityImports(unittest.TestCase):
    def test_legacy_reader_module_keeps_its_command_line(self):
        with tempfile.TemporaryDirectory(prefix="board-reader-cli-") as data:
            code = f"import runpy, sys; sys.path.insert(0, {str(HERE)!r}); runpy.run_module('board.reader', run_name='__main__')"
            result = subprocess.run([sys.executable, "-I", "-B", "-c", code], env={**os.environ, "BOARD_DATA": data},
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["readings"], 0)
            self.assertFalse(report["passes"])

    def test_both_import_orders_share_identity_and_patches(self):
        for package, name in [(package, name) for package, names in MOVED.items() for name in names]:
            for canonical_first in (False, True):
                with self.subTest(name=name, canonical_first=canonical_first), tempfile.TemporaryDirectory(prefix="board-layout-") as data:
                    old, new = f"board.{name}", f"board.{package}.{name}"
                    first, second = (new, old) if canonical_first else (old, new)
                    code = f"""
import importlib, sys
from unittest.mock import patch
sys.path.insert(0, {str(HERE)!r})
a = importlib.import_module({first!r})
b = importlib.import_module({second!r})
assert a is b
with patch.object(a, '_compatibility_probe', object(), create=True):
    assert b._compatibility_probe is a._compatibility_probe
from board import {name} as legacy
assert legacy is a
from types import ModuleType
for owner in list(sys.modules.values()):
    if isinstance(owner, ModuleType) and owner.__name__.startswith("board."):
        for value in list(vars(owner).values()):
            if isinstance(value, ModuleType) and value.__name__ in ({old!r}, {new!r}):
                assert value is a, (owner.__name__, value.__name__)
"""
                    result = subprocess.run([sys.executable, "-I", "-c", code], env={**os.environ, "BOARD_DATA": data},
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
