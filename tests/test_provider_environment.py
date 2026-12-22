"""The tests' narrowed PATH keeps Git for Windows' own tools next to the git it finds.

A Git Bash shell finds mingw64\\bin\\git.exe first. That git runs clean filters, hooks and aliases through Git for
Windows' own sh and coreutils in usr\\bin, which only the Git\\cmd launcher adds by itself: with them left off the
narrowed PATH, git crashed (exit 3221225477) on a test's clean filter. Built here on a Git for Windows folder layout
made in a temporary folder, on any system: git in mingw64\\bin, sh in usr\\bin.
"""

import os
import pathlib
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import provider_environment


class GitForWindowsLayout(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="git-for-windows-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        for folder in ("cmd", "mingw64/bin", "usr/bin"):
            (self.root / folder).mkdir(parents=True)
        # the files git and the launcher are found by; sh.exe in usr\bin is what marks Git for Windows' own root
        names = {"cmd": "git.exe", "mingw64/bin": "git.exe" if os.name == "nt" else "git", "usr/bin": "sh.exe"}
        for folder, name in names.items():
            f = self.root / folder / name
            f.write_bytes(b"")
            f.chmod(0o755)
        self.system32 = self.root / "Windows" / "System32"

    def narrowed_path(self):
        """isolate_provider_discovery's PATH when the shell's PATH names mingw64\\bin first (as Git Bash does)."""
        shell_path = os.pathsep.join([str(self.root / "mingw64" / "bin"), str(self.root / "cmd")])
        environ = {"PATH": shell_path, "SystemRoot": str(self.system32.parent)}
        env = {}
        with mock.patch.dict(os.environ, environ):
            os.environ.pop("GIT_EXEC_PATH", None)             # (set inside a git hook: not the shell's own git)
            if os.name == "nt":
                provider_environment.isolate_provider_discovery(env, self.root / "isolated")
            else:
                # the module takes the Windows way by os.name; pathlib and shutil stay the system's own
                windows = types.SimpleNamespace(name="nt", path=os.path, environ=os.environ, pathsep=os.pathsep)
                with mock.patch.object(provider_environment, "os", windows):
                    provider_environment.isolate_provider_discovery(env, self.root / "isolated")
        return [os.path.normcase(p) for p in env["PATH"].split(os.pathsep)]

    def test_git_found_in_mingw64_keeps_git_for_windows_sh_and_coreutils_on_path(self):
        path = self.narrowed_path()
        found = os.path.normcase(str(self.root / "mingw64" / "bin"))
        self.assertIn(found, path)                                     # the git the shell's PATH names first
        self.assertIn(os.path.normcase(str(self.root / "usr" / "bin")), path, path)   # its sh and coreutils
        self.assertIn(os.path.normcase(str(self.root / "cmd")), path, path)
        self.assertIn(os.path.normcase(str(self.system32)), path, path)
        self.assertNotIn(os.path.normcase(str(self.root)), path)      # never the whole install folder


if __name__ == "__main__":
    unittest.main()
