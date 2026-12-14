"""Rights-file writes through shell paths and evaluated payloads remain guarded."""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-rights-wrappers-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, policy

assert config.DATA == TMP, "tests must never touch the real data folder"


class RightsShellWrappers(unittest.TestCase):
    def test_absolute_shell_writes_are_guarded(self) -> None:
        for command in (
            '/bin/bash -c "echo x > policy.json"',
            '/bin/sh -c "rm authority.md"',
            '/usr/bin/bash -lc "cp replacement policy.json"',
            'env /bin/bash -c "git restore policy.json"',
            '& "C:\\Program Files\\Git\\bin\\bash.exe" -c "echo x > policy.json"',
            'C:\\Windows\\System32\\cmd.exe /c "echo x > policy.json"',
            '& "C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command "Set-Content board-settings.json x"',
        ):
            with self.subTest(command=command):
                self.assertTrue(policy.rights_changed(command))
                self.assertIn("machine-setup", dict(policy.board_own(command)))

    def test_evaluated_writes_are_guarded(self) -> None:
        for command in (
            "bash -c \"eval 'echo x > policy.json'\"",
            "bash -c \"eval 'rm authority.md'\"",
            "bash -c \"eval 'cp replacement board-settings.json'\"",
            "eval 'echo x > policy.json'",
            "powershell -Command \"iex 'echo x > policy.json'\"",
            "pwsh -Command \"Invoke-Expression -Command 'echo x > policy.json'\"",
            "/bin/bash -c \"eval 'echo x > policy.json'\"",
        ):
            with self.subTest(command=command):
                self.assertTrue(policy.rights_changed(command))
                self.assertIn("machine-setup", dict(policy.board_own(command)))

    def test_reads_and_quoted_redirects_are_not_writes(self) -> None:
        for command in (
            '/bin/bash -c "cat policy.json"',
            "/bin/bash -c \"echo 'x > policy.json'\"",
            "bash -c \"eval 'cat policy.json'\"",
            "eval \"echo 'x > policy.json'\"",
            "pwsh -Command \"iex 'Get-Content policy.json'\"",
            "bash -c \"printf '%s' 'eval x > policy.json'\"",
        ):
            with self.subTest(command=command):
                self.assertFalse(policy.rights_changed(command))
                self.assertNotIn("machine-setup", dict(policy.board_own(command)))


if __name__ == "__main__":
    unittest.main()
