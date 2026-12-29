"""Snapshot or delete a board's VPS (docs/fleet.md). Standard library only; the provider's own calls are in the adapter
file next to this script (named by BOARD_VPS_PROVIDER), like create_board_server.py.

  python -I deploy/vps/server_lifecycle.py snapshot --name board-2 --description "board-2 fleet snapshot"
  python -I deploy/vps/server_lifecycle.py delete --name board-2

Output the fleet tool reads: "snapshot: <image id> of <name>" and "deleted: <name>". This script does not decide whether
a machine may go: board/fleet_lifecycle.py checks the drain, the running threads and the unpushed work first. A stopped
server still bills, so a machine is shut down by taking a snapshot and then deleting it. The provider's token stays in
the environment (see the adapter)."""
import argparse
import importlib.util
import os
import pathlib
import re
import sys

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
REQUIRED_ADAPTER_ATTRS = ("SIGN_IN_HINT", "credentials_ready", "snapshot_server", "delete_server")


def load_provider(provider_name: str | None = None):
    """The adapter file next to this script, named by BOARD_VPS_PROVIDER (no default: python -I leaves the script's
    folder off sys.path, so it is loaded by path)."""
    provider = (provider_name if provider_name is not None else os.environ.get("BOARD_VPS_PROVIDER", "")).strip()
    if not provider:
        raise SystemExit("BOARD_VPS_PROVIDER is not set: name the adapter file next to this script, without .py (docs/vps.md)")
    path = pathlib.Path(__file__).with_name(f"{provider}.py")
    if (
        not re.fullmatch(r"[a-z0-9_]+", provider)
        or not path.is_file()
        or path.resolve() == pathlib.Path(__file__).resolve()
    ):
        raise SystemExit(f"BOARD_VPS_PROVIDER={provider!r}: no adapter file {path.name} next to this script")
    spec = importlib.util.spec_from_file_location(f"vps_{provider}", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"BOARD_VPS_PROVIDER={provider!r}: could not load adapter file {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    missing = [attr for attr in REQUIRED_ADAPTER_ATTRS if not hasattr(module, attr)]
    if missing:
        raise SystemExit(f"BOARD_VPS_PROVIDER={provider!r}: adapter {path.name} is missing {', '.join(missing)}")
    return module


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("snapshot", help="take a snapshot image of the server and print its id")
    s.add_argument("--name", required=True)
    s.add_argument("--description", default="")
    d = sub.add_parser("delete", help="delete the server (a snapshot taken before is what brings it back)")
    d.add_argument("--name", required=True)
    a = ap.parse_args(argv)
    if not _NAME.match(a.name):
        print("--name: lower-case letters, digits and dashes", file=sys.stderr)
        return 2
    vps = load_provider()
    if not vps.credentials_ready():
        print(vps.SIGN_IN_HINT, file=sys.stderr)
        return 2
    try:
        if a.command == "snapshot":
            print(f"snapshot: {vps.snapshot_server(a.name, a.description or f'{a.name} fleet snapshot')} of {a.name}")
        else:
            print(f"deleted: {a.name}" if vps.delete_server(a.name) else f"deleted: {a.name} (there was no such server)")
    except RuntimeError as exc:
        print(f"{a.command} of {a.name} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
