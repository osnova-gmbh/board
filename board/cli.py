"""Console entry point for the packaged ``board`` CLI (``uv tool install board``)."""
from __future__ import annotations

import argparse
import importlib.metadata
import os
import sys
from collections.abc import Sequence

REQUIRED_ASSETS = (
    "static/index.html",
    "static/board.js",
    "static/board.css",
    "prompts/orchestrator-prompt.md",
    "board-settings.example.json",
    "authority.example.md",
    "policy.example.json",
)


def package_version() -> str:
    """Return the installed ``board`` package version, or ``0.1.0`` in an unbuilt checkout."""
    try:
        return importlib.metadata.version("board")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="board",
        description="Board: a local control panel for coding agents, threads, permission cards, and an orchestrator.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    parser.add_argument("--port", type=int, default=None, help="TCP port to listen on (sets BOARD_PORT, default 7820).")
    parser.add_argument("--data", type=str, default=None, help="Data directory for board.db and runtime files (sets BOARD_DATA).")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the browser on startup (sets BOARD_NO_BROWSER=1).")
    parser.add_argument("--check-assets", action="store_true", help="Verify bundled static and prompt assets are readable, then exit.")
    return parser


def check_assets() -> list[str]:
    """Verify all required bundled assets are readable and non-empty. Returns missing/unreadable asset names."""
    from . import config

    missing: list[str] = []
    for rel in REQUIRED_ASSETS:
        try:
            data = config.read_asset_bytes(rel)
            if not data:
                missing.append(rel)
        except OSError:
            missing.append(rel)
    return missing


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.port is not None:
        if not (1 <= args.port <= 65535):
            parser.error(f"--port must be between 1 and 65535, got {args.port}")
        os.environ["BOARD_PORT"] = str(args.port)
    if args.data is not None:
        os.environ["BOARD_DATA"] = args.data
    if args.no_browser:
        os.environ["BOARD_NO_BROWSER"] = "1"
    if args.check_assets:
        missing = check_assets()
        if missing:
            print(f"board: missing bundled assets: {', '.join(missing)}", file=sys.stderr)
            return 1
        print(f"board {package_version()}: all {len(REQUIRED_ASSETS)} bundled assets verified")
        return 0
    from . import app

    app.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
