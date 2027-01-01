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

CLI = "hcloud"  # the provider CLI that scripts outside this file take from VPS_CLI
CLI_PATH_ENV = "HCLOUD"  # names a CLI file to use instead of the one on PATH
TOKEN_ENV = "HCLOUD_TOKEN"  # noqa: S105 (a variable name, not a secret); the CLI reads its API token from this variable
DEFAULT_SIZE = "cx23"  # the smallest that runs a board and an agent
SIZE_TIERS = {"small": "cx23", "medium": "cx33", "large": "cx43"}  # the board's size tiers (board/provisioner.py)
DEFAULT_LOCATIONS = "fsn1,nbg1,hel1"  # tried in order
DEFAULT_IMAGE = "ubuntu-24.04"

SIGN_IN_HINT = f"set {TOKEN_ENV} in the environment, or sign {CLI} in ({CLI} context create <name>)"


def hc(*args: str, want_json: bool = False):
    exe = os.environ.get(CLI_PATH_ENV) or shutil.which(CLI) or CLI
    cmd = [exe, *args, *(["-o", "json"] if want_json else [])]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"{CLI} {' '.join(args[:3])}: {done.stderr.strip() or done.stdout.strip()}")
    return json.loads(done.stdout) if want_json else done.stdout.strip()


def credentials_ready() -> bool:
    if os.environ.get(TOKEN_ENV):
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


MANAGED_SELECTOR = "managed-by=board-deploy,role=board"   # the labels create_server puts on every machine it makes


def _require_managed(name: str) -> None:
    """Refuse to snapshot or delete a server this deployment did not make: the name alone could match any server in the
    project, so it must also carry both labels create_server sets."""
    managed = {s["name"] for s in hc("server", "list", "--selector", MANAGED_SELECTOR, want_json=True) or []}
    if name not in managed:
        raise RuntimeError(f"server {name} lacks the labels {MANAGED_SELECTOR}: not made by the board's deployment, "
                           "refusing to touch it")


def create_server(name: str, size: str, location: str, ssh_key: str, firewall: str, user_data: str | None,
                  image: str | None = None) -> None:
    """Raises RuntimeError when this location cannot take the machine (the caller tries the next one). image: a
    snapshot id from snapshot_server(); the stock Ubuntu image when empty."""
    hc("server", "create", "--name", name, "--type", size, "--image", image or DEFAULT_IMAGE, "--location", location,
       "--ssh-key", ssh_key, "--firewall", firewall, *(["--user-data-from-file", user_data] if user_data else []),
       "--label", "role=board", "--label", "managed-by=board-deploy")


def firewall_applied(name: str, firewall_id: int) -> bool:
    server = hc("server", "describe", name, want_json=True)
    attached = (server.get("public_net") or {}).get("firewalls") or []
    return any(item.get("id") == firewall_id and item.get("status") == "applied" for item in attached)


def server_ip(name: str) -> str:
    return hc("server", "ip", name)


def _snapshot_ids(name: str) -> set[int]:
    images = hc("image", "list", "--type", "snapshot", "--selector", f"snapshot-of={name}", want_json=True) or []
    return {int(i["id"]) for i in images if "id" in i}


def snapshot_server(name: str, description: str) -> str:
    """Take a snapshot image of the server and return its id. The snapshot carries the label snapshot-of=<name>: when the
    CLI's text names no id, the snapshot with that label that was not there before is the one (so none is left unrecorded). Raises
    RuntimeError when there is no such server or the provider refuses."""
    if not server_exists(name):
        raise RuntimeError(f"no server named {name}")
    _require_managed(name)
    before = _snapshot_ids(name)
    out = hc("server", "create-image", "--type", "snapshot", "--description", description,
             "--label", f"snapshot-of={name}", "--label", "managed-by=board-deploy", name)
    found = re.search(r"Image (\d+)", out)
    if found:
        return found.group(1)
    ids = sorted(_snapshot_ids(name) - before)
    if not ids:
        raise RuntimeError(f"snapshot of {name}: the provider reported no image id and none is labelled")
    return str(ids[-1])


def delete_server(name: str) -> bool:
    """Delete the server (it stops billing only when deleted, not when shut down). False when there was none. Raises
    RuntimeError for a server without the board's labels."""
    if not server_exists(name):
        return False
    _require_managed(name)
    hc("server", "delete", name)
    return True
