"""Push a fleet machine's credentials from the vault over SSH on the tailnet (board/fleet_secrets.py,
docs/fleet-secrets.md). For the controller, where the owner is signed in to the vault: never from a fleet machine.

  python scripts/fleet_secrets.py push --host board-3.tail0000.ts.net [--host ...]     # GitHub, Claude, Codex
  python scripts/fleet_secrets.py refresh --host board-3.tail0000.ts.net              # only a fresh GitHub token

The vault is board-settings.json "fleet": {"vault": "<Key Vault name>"} (no default). Hosts come as arguments; the
fleet registry will hand them over later. No value is printed: only which file was written, with its mode. Exit code
0 when every host got its files, 1 otherwise, 2 for a setting or argument that stops before anything is read.

BOARD_FLEET_AZ and BOARD_FLEET_SSH (a JSON list, e.g. ["python", "fake_ssh.py"]) replace the az and ssh commands:
the tests use them for stand-ins that record calls."""
import argparse
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from board import fleet_secrets as fs


def _command(env: str, default: str) -> list[str]:
    raw = os.environ.get(env)
    if not raw:
        return [default]
    try:
        cmd = json.loads(raw)
    except ValueError:
        cmd = None
    if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd)):
        raise fs.FleetSecretsError(f"{env} must be a JSON list of strings")
    return cmd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name, text in (("push", "write GitHub and engine credentials, and the GitHub refresh timer"),
                       ("refresh", "write only a fresh GitHub token")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--host", action="append", required=True, help="a fleet machine's tailnet host (repeatable)")
    args = ap.parse_args(argv)
    try:
        settings = fs.fleet_settings()
        hosts = [fs.check_host(h) for h in args.host]
        source = fs.KeyVaultSource(settings.vault, az=_command("BOARD_FLEET_AZ", "az"))
        ssh = _command("BOARD_FLEET_SSH", "ssh")
    except fs.FleetSecretsError as e:
        print(f"fleet_secrets: {e}", file=sys.stderr)
        return 2
    ok = True
    for host in hosts:
        try:
            result = fs.push(source, settings, host, ssh=ssh, github_only=args.command == "refresh")
        except fs.FleetSecretsError as e:
            print(f"{host}: stopped: {e}", file=sys.stderr)
            ok = False
            continue
        ok = ok and result.ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
