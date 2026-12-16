"""The stand-in Claude CLI as a program the board (BOARD_CLAUDE) or the cloud runner can start.

make_claude(folder) gives the path of a `claude` that runs fake_claude.py with this interpreter: on Linux and macOS a
shell wrapper; on Windows a real claude.exe (the board refuses .cmd files), made from pip's console launcher
(pip._vendor.distlib, a private module of pip: the launcher exe, then the interpreter line, then a zip whose __main__
runs the fake)."""
import io
import os
import pathlib
import shlex
import sys
import zipfile

FAKE = pathlib.Path(__file__).resolve().parent / "fake_claude.py"


def make_python_cli(folder: pathlib.Path, script: pathlib.Path, *, name: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = folder / name
        if not exe.is_file():
            exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n', encoding="utf-8")
            exe.chmod(0o755)
        return str(exe)
    import pip._vendor.distlib as distlib
    exe = folder / (name + ".exe")
    if not exe.is_file():
        launcher = (pathlib.Path(distlib.__file__).parent / "t64.exe").read_bytes()
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as z:
            z.writestr("__main__.py", f"import runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
        exe.write_bytes(launcher + b'#!"' + sys.executable.encode() + b'"\n' + body.getvalue())
    return str(exe)


def make_claude(folder: pathlib.Path) -> str:
    return make_python_cli(folder, FAKE, name="claude")
