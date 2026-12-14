"""An unsuccessful compatibility import must fail again, never reuse partial state."""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent


class FailedImport(unittest.TestCase):
    def test_repeated_imports_fail_without_leaving_a_partial_module(self):
        with tempfile.TemporaryDirectory(prefix="board-alias-") as folder:
            root = pathlib.Path(folder)
            package = root / "aliasfixture"
            current = package / "current"
            current.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (current / "__init__.py").write_text("", encoding="utf-8")
            (package / "legacy.py").write_text("from board.core.compat import alias\nalias(__name__, 'aliasfixture.current.broken')\n",
                                               encoding="utf-8")
            (current / "broken.py").write_text("raise RuntimeError('initialization failed')\n", encoding="utf-8")
            code = f"""
import importlib, sys
sys.path[:0] = [{str(HERE)!r}, {str(root)!r}]
for attempt in range(2):
    try:
        importlib.import_module('aliasfixture.legacy')
    except RuntimeError as error:
        assert str(error) == 'initialization failed'
    else:
        raise AssertionError('a partial module survived the previous failure')
    assert 'aliasfixture.legacy' not in sys.modules
    assert 'aliasfixture.current.broken' not in sys.modules
    assert not hasattr(sys.modules['aliasfixture.current'], 'broken')
"""
            result = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True,
                                    env={**os.environ, "BOARD_DATA": str(root / "data")}, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
