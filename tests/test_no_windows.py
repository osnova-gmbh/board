"""On Windows nothing the board, its cloud runner or its tests start may open a window on the user's desktop: every
child gets a hidden console unless the call chose its own flags (19 Dec: dozens of windows during a test run)."""
import os
import pathlib
import subprocess
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent


@unittest.skipUnless(os.name == "nt", "windows only")
class NoWindows(unittest.TestCase):
    def test_the_test_process_starts_children_with_a_hidden_console(self):
        self.assertTrue(getattr(subprocess.Popen, "_board_no_window", False))

    def test_the_cloud_runner_starts_children_with_a_hidden_console(self):
        # a real child of a real cloud_runner process: it reports the flags its parent gave it (no console window
        # means GetConsoleWindow returns a window that is not visible)
        code = ("import sys, subprocess; sys.argv=['cloud_runner']; sys.path.insert(0, '.'); import cloud_runner; "
                "out = subprocess.run([sys.executable, '-c', 'import ctypes; h = ctypes.windll.kernel32.GetConsoleWindow(); "
                "print(1 if h and ctypes.windll.user32.IsWindowVisible(h) else 0)'], capture_output=True, text=True).stdout; "
                "print(getattr(subprocess.Popen, '_board_no_window', False), out.strip())")
        p = subprocess.run([sys.executable, "-I", "-c", code], cwd=HERE, capture_output=True, text=True, timeout=60,
                           creationflags=0x00000008)          # DETACHED_PROCESS: a parent with no console at all
        self.assertEqual(p.stdout.split(), ["True", "0"], p.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()
