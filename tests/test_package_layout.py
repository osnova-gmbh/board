"""Old imports and packaged helpers share one module, including patched state."""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent


class CompatibilityImports(unittest.TestCase):
    def test_both_import_orders_share_identity_and_patches(self):
        for name in ("shapes", "textrules", "ghcalls"):
            for canonical_first in (False, True):
                with self.subTest(name=name, canonical_first=canonical_first), tempfile.TemporaryDirectory(prefix="board-layout-") as data:
                    old, new = f"board.{name}", f"board.core.{name}"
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
"""
                    result = subprocess.run([sys.executable, "-I", "-c", code], env={**os.environ, "BOARD_DATA": data},
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
