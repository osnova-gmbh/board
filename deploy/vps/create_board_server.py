"""Create a VPS for a board (docs/vps.md). Standard library only; the provider's own calls are in one adapter file next to it.

Ubuntu 24.04, the owner's SSH key, and a firewall that lets in Tailscale's direct-connection port and ping, and SSH from
one address (the admin's) unless --no-public-ssh is given: then SSH is reachable over the tailnet only, which a
--user-data file (deploy/vps/render_cloud_init.py) joins on first boot. The board itself is never reachable from the
internet: it listens on 127.0.0.1 and reaches the owner's devices through Tailscale (deploy/linux/enable-tailnet.sh).

  python -I deploy/vps/create_board_server.py --name board-1 \\
      --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7

  python -I deploy/vps/create_board_server.py --name board-1 --ssh-key ~/.ssh/id_board.pub \\
      --no-public-ssh --user-data /dev/shm/board-1.yaml

The provider's API token stays in the environment of the machine that runs this (see the adapter), never on the command
line or in a file in the repository. Safe to run again: an existing key, firewall or VPS of that name is reused."""
import argparse
import importlib.util
import ipaddress
import os
import pathlib
import re
import sys
import time

REQUIRED_ADAPTER_ATTRS = (
    "SIGN_IN_HINT",
    "credentials_ready",
    "server_exists",
    "ensure_ssh_key",
    "ensure_firewall",
    "create_server",
    "firewall_applied",
    "server_ip",
)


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


def rules(admin_ip: str | None) -> list[dict]:
    """The firewall's rules; with no admin address there is no SSH rule at all (SSH comes over the tailnet)."""
    anywhere = ["0.0.0.0/0", "::/0"]
    ssh = [{"protocol": "tcp", "port": "22", "source_ips": [f"{admin_ip}/32"],
            "description": "SSH from the admin only"}] if admin_ip else []
    return [
        *ssh,
        {"protocol": "udp", "port": "41641", "source_ips": anywhere, "description": "Tailscale direct connections"},
        {"protocol": "icmp", "source_ips": anywhere, "description": "ping"},
    ]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="board-1")
    ap.add_argument("--type", default=None,
                    help="the machine size (default: BOARD_VPS_SIZE or the provider adapter's DEFAULT_SIZE)")
    ap.add_argument("--location", default=None,
                    help="locations to try, in order, comma separated (default: BOARD_VPS_LOCATIONS or the provider adapter's DEFAULT_LOCATIONS)")
    ap.add_argument("--ssh-key", required=True, help="the owner's public key file")
    ap.add_argument("--admin-ip", help="the IPv4 address SSH may come from (not with --no-public-ssh)")
    ap.add_argument("--no-public-ssh", action="store_true",
                    help="no SSH rule at all: SSH reaches the machine over the tailnet only (needs --user-data)")
    ap.add_argument("--force-close-ssh", action="store_true",
                    help="with --no-public-ssh on a VPS that already exists: remove its SSH rule anyway (only when it is "
                         "already in the tailnet: its user-data does not run again)")
    ap.add_argument("--image", default=None,
                    help="a snapshot id taken by server_lifecycle.py (default: BOARD_VPS_IMAGE or the adapter's default Ubuntu image)")
    ap.add_argument("--user-data", help="a filled cloud-init file (deploy/vps/render_cloud_init.py) run on first boot")
    a = ap.parse_args(argv)
    vps = load_provider()
    if not vps.credentials_ready():
        print(vps.SIGN_IN_HINT, file=sys.stderr)
        return 2
    pub = pathlib.Path(a.ssh_key).expanduser()
    if not pub.is_file() or not pub.read_text(encoding="utf-8").startswith("ssh-"):
        print("--ssh-key: a public key file (ssh-ed25519 ...)", file=sys.stderr)
        return 2
    if a.no_public_ssh:
        if a.admin_ip:
            print("--no-public-ssh and --admin-ip exclude each other", file=sys.stderr)
            return 2
        if not a.user_data:
            print("--no-public-ssh needs --user-data: nothing else would join the machine to the tailnet", file=sys.stderr)
            return 2
    elif not a.admin_ip:
        print("--admin-ip is required (or --no-public-ssh with --user-data)", file=sys.stderr)
        return 2
    else:
        try:
            ip = ipaddress.ip_address(a.admin_ip)
        except ValueError:
            ip = None
        if ip is None or ip.version != 4 or not ip.is_global:
            print("--admin-ip: a public IPv4 address", file=sys.stderr)
            return 2
    user_data = None
    if a.user_data:
        ud = pathlib.Path(a.user_data).expanduser()
        text = ud.read_text(encoding="utf-8") if ud.is_file() else ""
        if not text.startswith("#cloud-config"):
            print("--user-data: a cloud-init file starting with #cloud-config", file=sys.stderr)
            return 2
        if re.search(r"@[A-Z_]+@", text):
            print("--user-data: the file still holds @PLACEHOLDER@ values: fill it with render_cloud_init.py", file=sys.stderr)
            return 2
        user_data = str(ud)

    size = (a.type or os.environ.get("BOARD_VPS_SIZE", "") or getattr(vps, "DEFAULT_SIZE", "")).strip()
    size = getattr(vps, "SIZE_TIERS", {}).get(size, size)   # a tier (small, medium, large) or the provider's own type
    locations_raw = (a.location or os.environ.get("BOARD_VPS_LOCATIONS", "") or getattr(vps, "DEFAULT_LOCATIONS", "")).strip()
    locations = [x.strip() for x in locations_raw.split(",") if x.strip()]
    image = (a.image or os.environ.get("BOARD_VPS_IMAGE", "")).strip() or None

    existed = vps.server_exists(a.name)
    if existed and a.no_public_ssh and not a.force_close_ssh:
        # its firewall would lose the SSH rule, and user-data runs on a new machine's first boot only: nothing would
        # join an existing VPS to the tailnet, so it could end up unreachable
        print(f"{a.name} already exists: --no-public-ssh would remove its SSH rule, and --user-data does not run on it "
              f"again. Check that {a.name} shows in `tailscale status`, then add --force-close-ssh.", file=sys.stderr)
        return 2
    if not existed:
        if not size:
            print("--type (or BOARD_VPS_SIZE) is required: the provider adapter defines no DEFAULT_SIZE", file=sys.stderr)
            return 2
        if not locations:
            print("--location (or BOARD_VPS_LOCATIONS) is required: the provider adapter defines no DEFAULT_LOCATIONS",
                  file=sys.stderr)
            return 2
    key = vps.ensure_ssh_key(pub, f"owner-{time.strftime('%Y%m%d')}")
    print(f"ssh key: {key}")
    fw = f"{a.name}-fw"
    firewall_id = vps.ensure_firewall(fw, rules(None if a.no_public_ssh else a.admin_ip))

    if not existed:
        for loc in locations:
            print(f"creating {a.name} ({size} in {loc}) ...")
            try:
                vps.create_server(a.name, size, loc, key, fw, user_data, *([image] if image else []))
                break
            except RuntimeError as e:
                print(f"  not in {loc}: {e}", file=sys.stderr)
        else:
            print(f"could not create {a.name} as {size} in {','.join(locations)}", file=sys.stderr)
            return 1
    if not vps.firewall_applied(a.name, firewall_id):
        print(f"{a.name}: expected firewall {fw} (ID {firewall_id}) is not applied. Check the attachment at the provider.",
              file=sys.stderr)
        return 1
    print(f"firewall: {fw} applied")
    print(f"server: {a.name} at {vps.server_ip(a.name)}")
    if user_data and existed:
        print(f"note: {a.name} already existed: --user-data runs on a new machine's first boot only", file=sys.stderr)
    if a.no_public_ssh:
        print(f"ssh: no public SSH. Once {a.name} shows in the tailnet: ssh root@{a.name}")
    print("next: follow 'Set it up' in docs/vps.md to transfer and verify the deployment bundle")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
