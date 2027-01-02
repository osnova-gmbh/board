"""Moved to board/core/cli.py; this name stays the same module (board/core/__init__.py alias). ``python -m board.cli`` still works."""
from typing import TYPE_CHECKING

from .core import alias

if TYPE_CHECKING:
    from .core.cli import *  # noqa: F403

if __name__ == "__main__":
    import sys
    sys.exit(alias("board.cli", "cli").main())
alias(__name__, "cli")
