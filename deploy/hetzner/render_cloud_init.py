"""Fill deploy/hetzner/cloud-init.yaml.tmpl for one VPS (docs/vps.md). Standard library only.

  TAILSCALE_AUTH_KEY=tskey-auth-... python -I deploy/hetzner/render_cloud_init.py --hostname board-1 --out /dev/shm/board-1.yaml

The auth key comes from the environment, never from an argument: it must be a one-off key (not reusable, expiring within the
hour). The output file is created readable by its owner only; delete it after the server is created."""
import argparse
import os
import pathlib
import re
import sys

TEMPLATE = pathlib.Path(__file__).with_name("cloud-init.yaml.tmpl")
KEY = re.compile(r"tskey-[a-z]+-[A-Za-z0-9]+(-[A-Za-z0-9]+)?")
HOST = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def render(auth_key: str, hostname: str) -> str:
    if not KEY.fullmatch(auth_key):
        raise ValueError("the auth key is not a Tailscale key (tskey-auth-...)")
    if not HOST.fullmatch(hostname):
        raise ValueError("the hostname is lowercase letters, digits and hyphens")
    return TEMPLATE.read_text(encoding="utf-8").replace("@HOSTNAME@", hostname).replace("@TAILSCALE_AUTH_KEY@", auth_key)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hostname", required=True, help="the machine's name on the tailnet (the same as --name of the create script)")
    ap.add_argument("--out", required=True, help="where to write the filled file (a new file; mode 0600)")
    a = ap.parse_args(argv)
    try:
        text = render(os.environ.get("TAILSCALE_AUTH_KEY", ""), a.hostname)
    except ValueError as e:
        print(f"render_cloud_init: {e}", file=sys.stderr)
        return 2
    try:
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"render_cloud_init: {a.out} exists; remove it first", file=sys.stderr)
        return 2
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"wrote {a.out} (contains the one-off key: delete it after creating the server)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
