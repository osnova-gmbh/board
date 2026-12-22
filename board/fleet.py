"""The fleet registry: the board's own servers, in the `fleet_machines` table of board.db (docs/fleet.md).

Everything here is run by hand through scripts/fleet.py; nothing scales by itself. The registry knows each machine's
name, the address SSH reaches it on, its tailnet name (health goes over the tailnet), the board commit it was pinned
to, and the last health answer. Labels are filtered on the way in and on the way out: only a few plain keys
(`ALLOWED_LABEL_KEYS`) with short lower-case values are kept, and values that name where or with whom a machine is
hosted are dropped, so the page never shows them.

Outside calls go through two seams, both named by constants so a test can stand in for them:
- `CREATE_SCRIPT`, the deployment folder's create script, run with this Python (never a provider API from here);
- the `ssh` command (`BOARD_FLEET_SSH` names another executable), for provisioning and the delete checks.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# The one path to the deployment folder's create script (the folder is being renamed to deploy/vps).
CREATE_SCRIPT = "deploy/vps/create_board_server.py"
HEALTH_PATH = "/api/health"
STATES = ("created", "provisioned", "healthy", "unhealthy", "deleted")
ALLOWED_LABEL_KEYS = ("role", "pool", "tier", "purpose")
# Values that look like a data-centre or region code (abc1, xy-east-2, abc-dc3). Words that name the hosting company
# come from what the create call said (its options and output) and from BOARD_FLEET_HIDDEN_WORDS (comma-separated):
# the repository carries no such names itself.
_PLACE = re.compile(r"^[a-z]{2,4}\d{1,2}$|^[a-z]{2}-[a-z]+-\d+$|^[a-z]+-dc\d+$")
_VALUE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")

MIGRATION = (
    """CREATE TABLE IF NOT EXISTS fleet_machines (
        name TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        address TEXT NOT NULL DEFAULT '',
        tailnet_host TEXT NOT NULL DEFAULT '',
        labels_json TEXT NOT NULL DEFAULT '{}',
        pinned_commit TEXT NOT NULL DEFAULT '',
        health_json TEXT NOT NULL DEFAULT '{}',
        checked_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS fleet_machines_state ON fleet_machines(state)",
)


class FleetError(Exception):
    """A refusal or failure the tool reports to the person running it."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def hidden_words(extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    env = (os.environ.get("BOARD_FLEET_HIDDEN_WORDS") or "").split(",")
    return tuple(w for w in (x.strip().lower() for x in (*env, *extra)) if len(w) >= 3)


def clean_labels(labels: dict[str, Any], extra_words: tuple[str, ...] = ()) -> dict[str, str]:
    """Only allowed keys with short plain values that name no hosting company or location."""
    words = hidden_words(extra_words)
    out = {}
    for key, value in (labels or {}).items():
        k, v = str(key).strip().lower(), str(value).strip().lower()
        if (k in ALLOWED_LABEL_KEYS and _VALUE.match(v) and not _PLACE.match(v)
                and not any(w in v or v in w for w in words)):
            out[k] = v
    return out


def words_of(*texts: str) -> tuple[str, ...]:
    """The words of the create call's options and output: a label must not repeat where or with whom it runs."""
    return tuple({w for t in texts for w in re.split(r"[^a-z0-9]+", (t or "").lower()) if len(w) >= 3 and not w.isdigit()})


def parse_labels(items: list[str]) -> dict[str, str]:
    pairs = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise FleetError(f"label {item!r}: write key=value")
        pairs[key] = value
    return clean_labels(pairs)


class Registry:
    """The fleet_machines table. Each call opens its own short connection: no lock is held across SSH or HTTP."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con:
            migrate(con)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=5)
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def get(self, name: str) -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM fleet_machines WHERE name=?", (name,)).fetchone()
        return _row(row) if row else None

    def all(self, *, include_deleted: bool = False) -> list[dict[str, Any]]:
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT * FROM fleet_machines ORDER BY name").fetchall()
        machines = [_row(r) for r in rows]
        return [m for m in machines if include_deleted or m["state"] != "deleted"]

    def put(self, name: str, **fields: Any) -> dict[str, Any]:
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(f"unknown fleet state {fields['state']!r}")
        if "labels" in fields:
            fields["labels_json"] = json.dumps(clean_labels(fields.pop("labels")), sort_keys=True)
        if "health" in fields:
            fields["health_json"] = json.dumps(fields.pop("health"), sort_keys=True)
        now = _now()
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT 1 FROM fleet_machines WHERE name=?", (name,)).fetchone() is None:
                con.execute("INSERT INTO fleet_machines(name, state, created_at, updated_at) VALUES (?, ?, ?, ?)",
                            (name, fields.get("state", "created"), now, now))
            cols = sorted(fields)
            if cols:
                assignments = ", ".join(f"{c}=?" for c in cols)
                con.execute(f"UPDATE fleet_machines SET {assignments}, updated_at=? WHERE name=?",  # noqa: S608
                            (*(fields[c] for c in cols), now, name))
        machine = self.get(name)
        if machine is None:
            raise FleetError(f"{name} vanished from the registry")
        return machine


def migrate(con: sqlite3.Connection) -> None:
    """Add the fleet table to board.db. Idempotent, like the runs table: no schema version to bump."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fleet_machines'").fetchone():
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        for statement in MIGRATION:
            con.execute(statement)
        con.commit()
    except BaseException:
        con.rollback()
        raise


def _row(row: sqlite3.Row) -> dict[str, Any]:
    m = dict(row)
    m["labels"] = json.loads(m.pop("labels_json") or "{}")
    m["health"] = json.loads(m.pop("health_json") or "{}")
    return m


def view(machine: dict[str, Any]) -> dict[str, Any]:
    """What a page or `status` shows of one machine: no address, labels filtered again."""
    health = machine.get("health") or {}
    pinned = machine.get("pinned_commit") or ""
    running = str(health.get("running") or "")
    return {
        "name": machine["name"],
        "state": machine["state"],
        "labels": clean_labels(machine.get("labels") or {}),
        "pinned": pinned[:7],
        "running": running[:7],
        "onPin": bool(pinned and running and pinned.startswith(running)),
        "checkedAt": machine.get("checked_at") or "",
    }


# ---- outside calls -------------------------------------------------------------------------------------------------

def _ssh_exe() -> str:
    return os.environ.get("BOARD_FLEET_SSH") or "ssh"


def ssh(address: str, script: str, *, timeout: float = 900) -> subprocess.CompletedProcess:
    """Run a shell script as root on the machine. BatchMode: never ask for a password."""
    cmd = [_ssh_exe(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"root@{address}", script]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FleetError(f"ssh to {address}: {type(exc).__name__}") from exc


def check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise FleetError("machine name: lower-case letters, digits and dashes")
    return name


def create(reg: Registry, name: str, *, ssh_key: str, admin_ip: str, tailnet_host: str = "",
           labels: dict[str, str] | None = None, extra: list[str] | None = None, root: Path = ROOT) -> dict[str, Any]:
    """Run the deployment folder's create script and record the machine it reports."""
    check_name(name)
    current = reg.get(name)
    if current and current["state"] != "deleted":
        raise FleetError(f"{name} is already in the fleet ({current['state']})")
    script = Path(root) / CREATE_SCRIPT
    if not script.is_file():
        raise FleetError(f"no create script at {CREATE_SCRIPT}")
    cmd = [sys.executable, "-I", str(script), "--name", name, "--ssh-key", ssh_key, "--admin-ip", admin_ip,
           *(extra or [])]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False, cwd=root)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FleetError(f"create script: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise FleetError(f"create script failed ({done.returncode}): {_tail(done.stderr or done.stdout)}")
    found = re.search(rf"^server: {re.escape(name)} at (\S+)\s*$", done.stdout, re.M)
    if not found:
        raise FleetError("create script did not report the server's address")
    # the create call's own words (its options and what it printed, minus the machine's name and the generic words
    # every run prints) are kept off the labels
    said = set(words_of(" ".join(extra or []), done.stdout)) - set(words_of(name, _GENERIC_OUTPUT))
    kept = clean_labels(labels or {}, tuple(sorted(said)))
    return reg.put(name, state="created", address=found.group(1), tailnet_host=tailnet_host or name,
                   labels=kept, pinned_commit="", health={}, checked_at="")


_GENERIC_OUTPUT = "ssh key owner firewall applied server creating next follow set it up docs vps the and to transfer verify deployment bundle board role pool tier purpose"


def _tail(text: str, n: int = 300) -> str:
    return " ".join((text or "").split())[-n:]


def provision_script(commit: str) -> str:
    """Pin the board's checkout to one commit, install its dependencies and restart the service."""
    sha = shlex.quote(commit)
    inner = ("set -e; cd ~/board 2>/dev/null || { echo 'no board checkout: run the setup of docs/vps.md first' >&2; "
             f"exit 3; }}; git fetch -q origin; git checkout -q --detach {sha}; "
             f'test "$(git rev-parse HEAD)" = {sha}; uv sync --no-dev -q')
    return f"set -eu; sudo -u board -H bash -lc {shlex.quote(inner)}; systemctl restart board; echo pinned {sha}"


def provision(reg: Registry, name: str, commit: str) -> dict[str, Any]:
    machine = _live(reg, name)
    if not _SHA.match(commit or ""):
        raise FleetError("provision needs a full 40-character commit")
    done = ssh(machine["address"], provision_script(commit))
    if done.returncode != 0 or f"pinned {commit}" not in done.stdout:
        raise FleetError(f"provision of {name} failed ({done.returncode}): {_tail(done.stderr or done.stdout)}")
    return reg.put(name, state="provisioned", pinned_commit=commit)


def health_url(machine: dict[str, Any]) -> str:
    host = machine.get("tailnet_host") or machine["name"]
    base = host if host.startswith(("http://", "https://")) else f"https://{host}"
    return base.rstrip("/") + HEALTH_PATH


def health(reg: Registry, name: str, *, timeout: float = 10) -> dict[str, Any]:
    """Read /api/health over the tailnet and record the answer. Healthy: ok, and running the pinned commit."""
    machine = _live(reg, name)
    try:
        with urllib.request.urlopen(health_url(machine), timeout=timeout) as resp:  # noqa: S310 - fixed https/http URL
            answer = json.loads(resp.read(65536).decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError) as exc:
        answer = {"ok": False, "error": type(exc).__name__}
    if not isinstance(answer, dict):
        answer = {"ok": False, "error": "not an object"}
    keep = {k: answer[k] for k in ("ok", "running", "folder", "branch", "dirty", "saveProblem", "error") if k in answer}
    pinned = machine.get("pinned_commit") or ""
    good = keep.get("ok") is True and (not pinned or pinned.startswith(str(keep.get("running") or "-")))
    return reg.put(name, state="healthy" if good else "unhealthy", health=keep, checked_at=_now())


BUSY_SCRIPT = r"""set -u
running=$(sudo -u board -H bash -lc 'cd ~/board && .venv/bin/python -I scripts/running_threads.py --json --data ~/board-data' 2>/dev/null) || running='"unreadable"'
unpushed=$(sudo -u board -H bash -lc 'for g in $(find ~ -maxdepth 5 -name .git -prune 2>/dev/null); do d=${g%/.git}; if [ -n "$(git -C "$d" status --porcelain 2>/dev/null)" ] || [ -n "$(git -C "$d" log --branches --not --remotes --oneline 2>/dev/null | head -1)" ]; then echo "$d"; fi; done')
printf '{"running": %s, "unpushed": [' "$running"
sep=''; for d in $unpushed; do printf '%s"%s"' "$sep" "${d##*/}"; sep=', '; done
printf ']}\n'
"""


def busy(machine: dict[str, Any]) -> dict[str, Any]:
    """What still lives on the machine: threads with a live run, and git folders with work not on a remote."""
    done = ssh(machine["address"], BUSY_SCRIPT, timeout=120)
    try:
        found = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 else None
    except (ValueError, IndexError):
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("running"), list):
        raise FleetError(f"could not read what runs on {machine['name']}: refusing to delete it")
    return {"running": [str(x) for x in found["running"]], "unpushed": [str(x) for x in found.get("unpushed") or []]}


def delete(reg: Registry, name: str, *, root: Path = ROOT) -> dict[str, Any]:
    """Retire a machine, refusing while threads run on it or work there is not pushed."""
    machine = _live(reg, name)
    if machine["address"]:
        found = busy(machine)
        reasons = []
        if found["running"]:
            reasons.append("running threads: " + ", ".join(found["running"]))
        if found["unpushed"]:
            reasons.append("unpushed work in: " + ", ".join(found["unpushed"]))
        if reasons:
            raise FleetError(f"{name} is busy ({'; '.join(reasons)}): not deleted")
    return reg.put(name, state="deleted")


def _live(reg: Registry, name: str) -> dict[str, Any]:
    machine = reg.get(check_name(name))
    if not machine or machine["state"] == "deleted":
        raise FleetError(f"{name} is not in the fleet")
    return machine
