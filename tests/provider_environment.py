"""Expose controlled provider installations without inheriting the host's paid CLIs."""

import os
from pathlib import Path
import shutil
import sys


def isolate_provider_discovery(env, directory, *provider_dirs):
    tools = [str(Path(sys.executable).parent)]
    # Git puts its own exec-path (GIT_EXEC_PATH, /usr/lib/git-core: git's helper programs, no curl or shell
    # tools) first on PATH for the hooks it runs. Inside the pre-push hook that folder's git was found and kept
    # instead of the one the user's PATH names, and the tests' other basic tools went missing.
    internal = os.path.normcase(os.path.abspath(os.environ["GIT_EXEC_PATH"])) if os.environ.get("GIT_EXEC_PATH") else ""
    outside = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                              if p and os.path.normcase(os.path.abspath(p)) != internal)
    git = shutil.which("git", path=outside) or shutil.which("git")
    if git:
        tools.append(str(Path(git).parent))
        if os.name == "nt":
            # Git for Windows runs hooks, filters and aliases through its own sh and coreutils (usr\bin). The Git\cmd
            # launcher adds them itself, but mingw64\bin\git.exe (what a Git Bash shell finds first) does not, and with
            # them missing git crashed on a clean filter: the tests then measured the shell they ran from, not the board.
            root = next((p for p in Path(git).resolve().parents if (p / "usr" / "bin" / "sh.exe").is_file()), None)
            if root is not None:
                tools += [str(root / "cmd"), str(root / "mingw64" / "bin"), str(root / "usr" / "bin")]
    if os.name == "nt":
        tools.append(str(Path(os.environ["SystemRoot"]) / "System32"))
    env["PATH"] = os.pathsep.join(dict.fromkeys([*map(str, provider_dirs), *tools]))
    for name in ("BOARD_CLAUDE", "BOARD_PI", "BOARD_AGY"):
        env[name] = str(directory / ("absent-" + name.lower()))
    for name in ("ProgramFiles", "LOCALAPPDATA", "APPDATA"):
        env[name] = str(directory / "provider-installs")
