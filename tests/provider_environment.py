"""Expose controlled provider installations without inheriting the host's paid CLIs."""

import os
from pathlib import Path
import shutil
import sys


def isolate_provider_discovery(env, directory, *provider_dirs):
    tools = [str(Path(sys.executable).parent)]
    git = shutil.which("git")
    if git:
        tools.append(str(Path(git).parent))
    if os.name == "nt":
        tools.append(str(Path(os.environ["SystemRoot"]) / "System32"))
    env["PATH"] = os.pathsep.join(dict.fromkeys([*map(str, provider_dirs), *tools]))
    for name in ("BOARD_CLAUDE", "BOARD_PI", "BOARD_AGY"):
        env[name] = str(directory / ("absent-" + name.lower()))
    for name in ("ProgramFiles", "LOCALAPPDATA", "APPDATA"):
        env[name] = str(directory / "provider-installs")
