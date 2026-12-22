"""Create a Hetzner Cloud server for a board (docs/vps.md), with the hcloud CLI. Standard library only.

Ubuntu 24.04, the owner's SSH key, and a firewall that lets in Tailscale's direct-connection port and ping, and SSH from
one address (the admin's) unless --no-public-ssh is given: then SSH is reachable over the tailnet only, which a
--user-data file (deploy/hetzner/render_cloud_init.py) joins on first boot. The board itself is never reachable from the internet: it listens on 127.0.0.1 and
reaches the owner's devices through Tailscale (deploy/linux/enable-tailnet.sh).

  python -I deploy/hetzner/create_board_server.py --name board-1 --type cx23 --location fsn1,nbg1 \\
      --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7

  python -I deploy/hetzner/create_board_server.py --name board-1 --ssh-key ~/.ssh/id_board.pub \\
      --no-public-ssh --user-data /dev/shm/board-1.yaml

The API token comes from HCLOUD_TOKEN in the environment or from hcloud's active context (a board's server, signed in
with `hcloud context create`): never on the command line or in a file in the repository. Safe to run again: an existing key, firewall or server of that name is reused."""
import argparse
import ipaddress
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time


def hc(*args: str, want_json: bool = False):
    exe = os.environ.get("HCLOUD") or shutil.which("hcloud") or "hcloud"
    cmd = [exe, *args, *(["-o", "json"] if want_json else [])]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"hcloud {' '.join(args[:3])}: {done.stderr.strip() or done.stdout.strip()}")
    return json.loads(done.stdout) if want_json else done.stdout.strip()


def fingerprint(pub: pathlib.Path) -> str:
    """The MD5 fingerprint Hetzner shows for a public key ("aa:bb:..")."""
    import base64
    import hashlib
    blob = base64.b64decode(pub.read_text(encoding="utf-8").split()[1])
    digest = hashlib.md5(blob, usedforsecurity=False).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def rules(admin_ip: str | None) -> list[dict]:
    """The firewall's rules; with no admin address there is no SSH rule at all (SSH comes over the tailnet)."""
    anywhere = ["0.0.0.0/0", "::/0"]
    ssh = [{"direction": "in", "protocol": "tcp", "port": "22", "source_ips": [f"{admin_ip}/32"],
            "description": "SSH from the admin only"}] if admin_ip else []
    return [
        *ssh,
        {"direction": "in", "protocol": "udp", "port": "41641", "source_ips": anywhere, "description": "Tailscale direct connections"},
        {"direction": "in", "protocol": "icmp", "source_ips": anywhere, "description": "ping"},
    ]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="board-1")
    ap.add_argument("--type", default="cx23", help="cx23 is the smallest that runs a board and an agent")
    ap.add_argument("--location", default="fsn1,nbg1,hel1", help="locations to try, in order")
    ap.add_argument("--ssh-key", required=True, help="the owner's public key file")
    ap.add_argument("--admin-ip", help="the IPv4 address SSH may come from (not with --no-public-ssh)")
    ap.add_argument("--no-public-ssh", action="store_true",
                    help="no SSH rule at all: SSH reaches the machine over the tailnet only (needs --user-data)")
    ap.add_argument("--user-data", help="a filled cloud-init file (deploy/hetzner/render_cloud_init.py) run on first boot")
    a = ap.parse_args(argv)
    if not os.environ.get("HCLOUD_TOKEN"):
        try:
            active = hc("context", "active")
        except RuntimeError:
            active = ""
        if not active:
            print("set HCLOUD_TOKEN in the environment, or sign hcloud in (hcloud context create <name>)", file=sys.stderr)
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
        ip = ipaddress.ip_address(a.admin_ip)
        if ip.version != 4 or not ip.is_global:
            print("--admin-ip: a public IPv4 address", file=sys.stderr)
            return 2
    user_data: list[str] = []
    if a.user_data:
        ud = pathlib.Path(a.user_data).expanduser()
        text = ud.read_text(encoding="utf-8") if ud.is_file() else ""
        if not text.startswith("#cloud-config"):
            print("--user-data: a cloud-init file starting with #cloud-config", file=sys.stderr)
            return 2
        if re.search(r"@[A-Z_]+@", text):
            print("--user-data: the file still holds @PLACEHOLDER@ values: fill it with render_cloud_init.py", file=sys.stderr)
            return 2
        user_data = ["--user-data-from-file", str(ud)]

    fp = fingerprint(pub)
    key = next((k["name"] for k in hc("ssh-key", "list", want_json=True) or [] if k.get("fingerprint") == fp), "")
    if not key:
        key = f"owner-{time.strftime('%Y%m%d')}-{fp[:5].replace(':', '')}"
        hc("ssh-key", "create", "--name", key, "--public-key-from-file", str(pub))
    print(f"ssh key: {key}")

    fw = f"{a.name}-fw"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(rules(None if a.no_public_ssh else a.admin_ip), f)
    try:
        have = {x["name"] for x in hc("firewall", "list", want_json=True) or []}
        if fw in have:
            hc("firewall", "replace-rules", fw, "--rules-file", f.name)
        else:
            hc("firewall", "create", "--name", fw, "--rules-file", f.name)
    finally:
        pathlib.Path(f.name).unlink(missing_ok=True)
    firewall_id = hc("firewall", "describe", fw, want_json=True)["id"]

    servers = {s["name"]: s for s in hc("server", "list", want_json=True) or []}
    if a.name not in servers:
        for loc in [x.strip() for x in a.location.split(",") if x.strip()]:
            print(f"creating {a.name} ({a.type} in {loc}) ...")
            try:
                hc("server", "create", "--name", a.name, "--type", a.type, "--image", "ubuntu-24.04", "--location", loc,
                   "--ssh-key", key, "--firewall", fw, *user_data, "--label", "role=board", "--label", "managed-by=board-deploy")
                break
            except RuntimeError as e:
                print(f"  not in {loc}: {e}", file=sys.stderr)
        else:
            print(f"could not create {a.name} as {a.type} in {a.location}", file=sys.stderr)
            return 1
    server = hc("server", "describe", a.name, want_json=True)
    attached = (server.get("public_net") or {}).get("firewalls") or []
    if not any(item.get("id") == firewall_id and item.get("status") == "applied" for item in attached):
        print(f"{a.name}: expected firewall {fw} (ID {firewall_id}) is not applied. Check the attachment in Hetzner.",
              file=sys.stderr)
        return 1
    print(f"firewall: {fw} applied")
    addr = hc("server", "ip", a.name)
    print(f"server: {a.name} at {addr}")
    if user_data and a.name in servers:
        print(f"note: {a.name} already existed: --user-data runs on a new machine's first boot only", file=sys.stderr)
    if a.no_public_ssh:
        print(f"ssh: no public SSH. Once {a.name} shows in the tailnet: ssh root@{a.name}")
    print("next: follow 'Set it up' in docs/vps.md to transfer and verify the deployment bundle")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
