"""The board: a local control panel for the resumed threads.

Run:  python -I server.py      then open http://127.0.0.1:7820
Pressing send starts the thread's agent at once, headless:
  claude -p --resume <conversation> "<message>"   in the thread's folder
Permission requests come back through perm_mcp.py and show as Allow/Deny.
Only listens on 127.0.0.1. Needs nothing beyond Python 3.11 and the claude CLI.
The code lives in the board/ package (board/app.py starts it); this file is the entry point.
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:                    # `python -I` doesn't put this folder on sys.path
    sys.path.insert(0, str(HERE))

if __name__ == "__main__":
    # First run: a checkout's legacy data/ is copied into the per-user AppData folder (board/appdata.py), before any
    # module reads config.DATA. Child processes (hooks, the bridge, restarts) inherit the folder through BOARD_DATA.
    import os
    from board import appdata
    _layout = appdata.prepare(HERE)
    if _layout.hybrid:
        os.environ.setdefault("BOARD_DATA", str(_layout.data))

from board import app  # noqa: E402

if __name__ == "__main__":
    app.main()
