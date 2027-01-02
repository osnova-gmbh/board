"""The board: a local control panel for the resumed threads.

Run:  python -I server.py      then open http://127.0.0.1:7820
(server.py in the repository root is a one-line launcher kept for every systemd unit, start script, restart script and
running board that names it; ``python -I board/core/server.py`` is the same.)
Pressing send starts the thread's agent at once, headless:
  claude -p --resume <conversation> "<message>"   in the thread's folder
Permission requests come back through perm_mcp.py and show as Allow/Deny.
Only listens on 127.0.0.1. Needs nothing beyond Python 3.11 and the claude CLI.
The code lives in the board/ package (board/core/app.py starts it); this file is the entry point.
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parents[2]   # the board's own folder, above the board/ package
if str(HERE) not in sys.path:                    # `python -I` doesn't put this folder on sys.path
    sys.path.insert(0, str(HERE))

from board.core import app  # noqa: E402

if __name__ == "__main__":
    app.main()
