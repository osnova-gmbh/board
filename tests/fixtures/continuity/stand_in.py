"""The stand-in Claude CLI as a program the board (BOARD_CLAUDE) or the cloud runner can start.

make_claude(folder) gives the path of a `claude` that runs fake_claude.py with this interpreter: on Linux and macOS a
shell wrapper; on Windows a real claude.exe (the board refuses .cmd files), made from pip's console launcher
(pip._vendor.distlib, a private module of pip: the launcher exe, then the interpreter line, then a zip whose __main__
runs the fake); "" when the interpreter has no pip, and the caller skips."""
import io
import os
import pathlib
import sys
import zipfile

FAKE = pathlib.Path(__file__).resolve().parent / "fake_claude.py"


def make_claude(folder: pathlib.Path) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = folder / "claude"
        if not exe.is_file():
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
            exe.chmod(0o755)
        return str(exe)
    try:
        import pip._vendor.distlib as distlib
    except ImportError:                    # an interpreter without pip (CI's uv python): no launcher to make an exe from
        return ""
    exe = folder / "claude.exe"
    if not exe.is_file():
        launcher = (pathlib.Path(distlib.__file__).parent / "t64.exe").read_bytes()
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as z:
            z.writestr("__main__.py", f"import runpy\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n")
        exe.write_bytes(launcher + b'#!"' + sys.executable.encode() + b'"\n' + body.getvalue())
    return str(exe)
