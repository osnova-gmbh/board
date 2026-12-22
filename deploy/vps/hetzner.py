"""The one place that names the VPS provider: Hetzner Cloud, through the hcloud CLI. Standard library only.

create_board_server.py loads this file by path and calls the functions below; a second provider is a second file with the
same functions. The API token comes from HCLOUD_TOKEN in the environment or from hcloud's active context, never from an
argument or a file in the repository."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

SIGN_IN_HINT = "set HCLOUD_TOKEN in the environment, or sign hcloud in (hcloud context create <name>)"


def hc(*args: str, want_json: bool = False):
    exe = os.environ.get("HCLOUD") or shutil.which("hcloud") or "hcloud"
    cmd = [exe, *args, *(["-o", "json"] if want_json else [])]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"hcloud {' '.join(args[:3])}: {done.stderr.strip() or done.stdout.strip()}")
    return json.loads(done.stdout) if want_json else done.stdout.strip()


def credentials_ready() -> bool:
    if os.environ.get("HCLOUD_TOKEN"):
        return True
    try:
        return bool(hc("context", "active"))
    except RuntimeError:
        return False


def fingerprint(pub: pathlib.Path) -> str:
    """The MD5 fingerprint the provider shows for a public key ("aa:bb:..")."""
    import base64
    import hashlib
    blob = base64.b64decode(pub.read_text(encoding="utf-8").split()[1])
    digest = hashlib.md5(blob, usedforsecurity=False).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def ensure_ssh_key(pub: pathlib.Path, label: str) -> str:
    """The name of the provider's copy of this public key; uploaded once, by fingerprint."""
    fp = fingerprint(pub)
    key = next((k["name"] for k in hc("ssh-key", "list", want_json=True) or [] if k.get("fingerprint") == fp), "")
    if not key:
        key = f"{label}-{fp[:5].replace(':', '')}"
        hc("ssh-key", "create", "--name", key, "--public-key-from-file", str(pub))
    return key


def ensure_firewall(name: str, rules: list[dict]) -> int:
    """Create the firewall, or replace the rules of the one of that name; returns its id. Rules are the neutral
    {"protocol", "port", "source_ips", "description"} dicts of create_board_server.py."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump([{"direction": "in", **r} for r in rules], f)
    try:
        have = {x["name"] for x in hc("firewall", "list", want_json=True) or []}
        if name in have:
            hc("firewall", "replace-rules", name, "--rules-file", f.name)
        else:
            hc("firewall", "create", "--name", name, "--rules-file", f.name)
    finally:
        pathlib.Path(f.name).unlink(missing_ok=True)
    return hc("firewall", "describe", name, want_json=True)["id"]


def server_exists(name: str) -> bool:
    return name in {s["name"] for s in hc("server", "list", want_json=True) or []}


def create_server(name: str, size: str, location: str, ssh_key: str, firewall: str, user_data: str | None,
                  image: str | None = None) -> None:
    """Raises RuntimeError when this location cannot take the machine (the caller tries the next one). image: a
    snapshot id from snapshot_server(); the stock Ubuntu image when empty."""
    hc("server", "create", "--name", name, "--type", size, "--image", image or "ubuntu-24.04", "--location", location,
       "--ssh-key", ssh_key, "--firewall", firewall, *(["--user-data-from-file", user_data] if user_data else []),
       "--label", "role=board", "--label", "managed-by=board-deploy")


def firewall_applied(name: str, firewall_id: int) -> bool:
    server = hc("server", "describe", name, want_json=True)
    attached = (server.get("public_net") or {}).get("firewalls") or []
    return any(item.get("id") == firewall_id and item.get("status") == "applied" for item in attached)


def server_ip(name: str) -> str:
    return hc("server", "ip", name)


def snapshot_server(name: str, description: str) -> str:
    """Take a snapshot image of the server and return its id. Raises RuntimeError when there is no such server or the
    provider refuses."""
    if not server_exists(name):
        raise RuntimeError(f"no server named {name}")
    out = hc("server", "create-image", "--type", "snapshot", "--description", description, name)
    found = re.search(r"Image (\d+) created", out)
    if not found:
        raise RuntimeError(f"snapshot of {name}: the provider did not report an image id")
    return found.group(1)


def delete_server(name: str) -> bool:
    """Delete the server (it stops billing only when deleted, not when shut down). False when there was none."""
    if not server_exists(name):
        return False
    hc("server", "delete", name)
    return True
