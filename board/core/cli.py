"""Console entry point for the packaged ``board`` CLI (``uv tool install board``)."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import pathlib
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .. import plugins as _plugins_mod

REQUIRED_ASSETS = (
    "static/index.html",
    "static/board.js",
    "static/board.css",
    "prompts/orchestrator-prompt.md",
    "board-settings.example.json",
    "authority.example.md",
    "policy.example.json",
)


DYNAMIC_GROUPS = ("threads", "boards", "stats", "plugins", "processes")   # board/cli_dynamic.py


def package_version() -> str:
    """Return the installed ``board`` package version, or ``0.1.0`` in an unbuilt checkout."""
    try:
        return importlib.metadata.version("board")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _add_plugin_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plugin_parser = subparsers.add_parser(
        "plugin",
        help="Manage Board plugins (list, install, init, remove, enable, disable).",
        description="Manage standard Board plugins (drop-in directories, .zip archives, and installed packages).",
    )
    plugin_sub = plugin_parser.add_subparsers(dest="plugin_command")

    p_list = plugin_sub.add_parser("list", help="List built-in and discovered plugins.")
    p_list.add_argument("--data", dest="plugin_data", type=str, default=None, help="Override Board data directory.")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_install = plugin_sub.add_parser("install", help="Install a plugin from a directory or .zip archive.")
    p_install.add_argument("source", type=str, help="Path to a plugin directory or .zip archive containing plugin.json.")
    p_install.add_argument("--force", action="store_true", help="Overwrite an already-installed drop-in plugin.")
    p_install.add_argument("--data", dest="plugin_data", type=str, default=None, help="Override Board data directory.")

    p_init = plugin_sub.add_parser("init", help="Scaffold a new drop-in plugin from the standard template.")
    p_init.add_argument("plugin_id", type=str, help="New plugin id (lowercase slug).")
    p_init.add_argument("--dir", dest="init_dir", type=str, default=None, help="Parent directory to create <plugin-id>/ in (default: current directory).")
    p_init.add_argument("--name", type=str, default=None, help="Display name.")
    p_init.add_argument("--description", type=str, default=None, help="One-line description.")
    p_init.add_argument("--force", action="store_true", help="Write into an existing non-empty directory.")

    p_remove = plugin_sub.add_parser("remove", help="Remove an installed drop-in plugin.")
    p_remove.add_argument("plugin_id", type=str, help="Plugin id to remove.")
    p_remove.add_argument("--data", dest="plugin_data", type=str, default=None, help="Override Board data directory.")

    p_enable = plugin_sub.add_parser("enable", help="Enable a plugin in board-settings.json.")
    p_enable.add_argument("plugin_id", type=str, help="Plugin id to enable.")
    p_enable.add_argument("--data", dest="plugin_data", type=str, default=None, help="Override Board data directory.")

    p_disable = plugin_sub.add_parser("disable", help="Disable a plugin in board-settings.json.")
    p_disable.add_argument("plugin_id", type=str, help="Plugin id to disable.")
    p_disable.add_argument("--data", dest="plugin_data", type=str, default=None, help="Override Board data directory.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="board",
        description="Board: a local control panel for coding agents, threads, permission cards, and an orchestrator.",
        epilog="Commands on a running board (answers are JSON): " + ", ".join(DYNAMIC_GROUPS) + "  (board <group> --help).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    parser.add_argument("--port", type=int, default=None, help="TCP port to listen on (sets BOARD_PORT, default 7820).")
    parser.add_argument("--data", type=str, default=None, help="Data directory for board.db and runtime files (sets BOARD_DATA).")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the browser on startup (sets BOARD_NO_BROWSER=1).")
    parser.add_argument("--check-assets", action="store_true", help="Verify bundled static and prompt assets are readable, then exit.")
    subparsers = parser.add_subparsers(dest="command")
    _add_plugin_subparser(subparsers)
    return parser


def _plugin_registry_for_cli(data_dir: pathlib.Path | None) -> tuple[_plugins_mod.PluginRegistry, pathlib.Path]:
    from .. import plugins
    from . import config

    base = config.DATA if data_dir is None else data_dir
    reg = plugins.PluginRegistry(data_root=base)
    plugins.ensure_builtins_registered(reg)
    plugins.discover_plugins(reg)
    return reg, base


def _run_plugin_command(args: argparse.Namespace) -> int:
    data_str = getattr(args, "plugin_data", None) or args.data
    if data_str is not None:
        os.environ["BOARD_DATA"] = data_str
    data_dir = pathlib.Path(data_str) if data_str is not None else None
    subcmd = getattr(args, "plugin_command", None)
    if not subcmd:
        print("usage: board plugin {list,install,init,remove,enable,disable}", file=sys.stderr)
        return 2

    from .. import plugins

    if subcmd == "list":
        reg, _base = _plugin_registry_for_cli(data_dir)
        overview = reg.view()
        if getattr(args, "as_json", False):
            print(json.dumps(overview, indent=2, ensure_ascii=False))
            return 0
        items = overview["plugins"]
        if not items:
            print("No plugins found.")
            return 0
        for item in items:
            state = "enabled" if item["enabled"] else "disabled"
            print(f"{item['id']}\t{item['version']}\t{item['source']}\t{state}\t{item['name']}")
        return 0

    if subcmd == "install":
        try:
            res = plugins.install_plugin(args.source, data_dir=data_dir, force=bool(args.force))
        except (FileExistsError, FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
            print(f"board plugin install: {exc}", file=sys.stderr)
            return 1
        print(
            f"installed plugin {res['id']} ({res['manifest']['version']}) into {res['path']} "
            "[disabled by default]"
        )
        return 0

    if subcmd == "init":
        try:
            dest = plugins.init_plugin_template(
                args.plugin_id, target_dir=args.init_dir, name=args.name,
                description=args.description, force=bool(args.force),
            )
        except (FileExistsError, FileNotFoundError, ValueError, OSError) as exc:
            print(f"board plugin init: {exc}", file=sys.stderr)
            return 1
        print(f"created plugin {args.plugin_id} in {dest}\nnext: board plugin install {dest}")
        return 0

    if subcmd == "remove":
        try:
            res = plugins.remove_plugin(args.plugin_id, data_dir=data_dir)
        except KeyError:
            print(f"board plugin remove: unknown drop-in plugin: {args.plugin_id}", file=sys.stderr)
            return 1
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"board plugin remove: {exc}", file=sys.stderr)
            return 1
        print(f"removed plugin {res['id']}")
        return 0

    if subcmd in ("enable", "disable"):
        want = subcmd == "enable"
        reg, _base = _plugin_registry_for_cli(data_dir)
        try:
            info = reg.set_enabled(args.plugin_id, want, persist=True)
        except KeyError:
            print(f"board plugin {subcmd}: unknown plugin: {args.plugin_id}", file=sys.stderr)
            return 1
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"board plugin {subcmd}: {exc}", file=sys.stderr)
            return 1
        finally:
            reg.stop_all()
        print(f"plugin {info['id']} {'enabled' if want else 'disabled'}")
        return 0

    print(f"board plugin: unknown command: {subcmd}", file=sys.stderr)
    return 2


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
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["ops"]:                     # the dynamic CLI generated from describe() specs
        from ..plugins import cli as ops_cli
        return ops_cli.main(raw[1:])
    if raw and raw[0] in DYNAMIC_GROUPS:       # `board threads list`: the lazy CLI of a running board, nothing else imported
        from .. import cli_dynamic
        return cli_dynamic.main(raw)
    parser = build_parser()
    args = parser.parse_args(raw)
    if args.command == "plugin":
        return _run_plugin_command(args)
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
